"""
Price prediction model for DealSphere.

This module keeps the public API that the project already imports, but fixes the
broken path handling and adds an on-demand LSTM forecaster that can work from a
live product's price history.
"""

from __future__ import annotations

import logging
import os
import pickle
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
import torch
import torch.nn as nn
from torch.utils.data import DataLoader, Dataset

try:
    from django.conf import settings
except Exception:  # pragma: no cover - standalone usage outside Django
    settings = None

try:
    from sklearn.preprocessing import MinMaxScaler
except Exception:  # pragma: no cover - lightweight fallback when sklearn is absent
    class MinMaxScaler:  # type: ignore[override]
        def __init__(self, feature_range=(0, 1)):
            self.feature_range = feature_range
            self.data_min_ = 0.0
            self.data_max_ = 1.0

        def fit(self, data):
            array = np.asarray(data, dtype=float)
            self.data_min_ = float(np.min(array))
            self.data_max_ = float(np.max(array))
            return self

        def fit_transform(self, data):
            return self.fit(data).transform(data)

        def transform(self, data):
            array = np.asarray(data, dtype=float)
            lower, upper = self.feature_range
            scale = self.data_max_ - self.data_min_
            if scale == 0:
                return np.full_like(array, fill_value=lower, dtype=float)
            normalized = (array - self.data_min_) / scale
            return normalized * (upper - lower) + lower

        def inverse_transform(self, data):
            array = np.asarray(data, dtype=float)
            lower, upper = self.feature_range
            scale = upper - lower
            if scale == 0 or self.data_max_ == self.data_min_:
                return np.full_like(array, fill_value=self.data_min_, dtype=float)
            normalized = (array - lower) / scale
            return normalized * (self.data_max_ - self.data_min_) + self.data_min_

logger = logging.getLogger(__name__)


def _django_settings_configured() -> bool:
    return settings is not None and bool(getattr(settings, "configured", False))


class PriceDataset(Dataset):
    """Simple dataset wrapper for sequence forecasting."""

    def __init__(self, sequences, targets):
        self.sequences = torch.FloatTensor(sequences)
        self.targets = torch.FloatTensor(targets)

    def __len__(self):
        return len(self.sequences)

    def __getitem__(self, idx):
        return self.sequences[idx], self.targets[idx]


class LSTMPricePredictor(nn.Module):
    """Small LSTM model for single-feature price series."""

    def __init__(self, input_size=1, hidden_size=32, num_layers=2, output_size=1):
        super().__init__()
        self.hidden_size = hidden_size
        self.num_layers = num_layers
        self.lstm = nn.LSTM(input_size, hidden_size, num_layers, batch_first=True, dropout=0.15)
        self.fc1 = nn.Linear(hidden_size, 24)
        self.fc2 = nn.Linear(24, output_size)
        self.dropout = nn.Dropout(0.15)
        self.relu = nn.ReLU()

    def forward(self, x):
        h0 = torch.zeros(self.num_layers, x.size(0), self.hidden_size, device=x.device)
        c0 = torch.zeros(self.num_layers, x.size(0), self.hidden_size, device=x.device)
        out, _ = self.lstm(x, (h0, c0))
        out = out[:, -1, :]
        out = self.dropout(out)
        out = self.relu(self.fc1(out))
        return self.fc2(out)


class PricePredictor:
    """Price prediction system using LSTM neural networks."""

    def __init__(self, model_path=None, autoload_data=True):
        self.device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
        self.model = None
        self.scaler = None
        self.price_data = {}

        predictor_settings = ((getattr(settings, "AI_SETTINGS", {}) if _django_settings_configured() else {}) or {}).get("PRICE_PREDICTOR", {})
        self.sequence_length = max(int(predictor_settings.get("sequence_length", 30) or 30), 2)
        self.prediction_days = max(int(predictor_settings.get("prediction_days", 7) or 7), 1)
        self.training_epochs = max(int(predictor_settings.get("epochs", 40) or 40), 1)
        self.training_batch_size = max(int(predictor_settings.get("batch_size", 32) or 32), 1)

        model_path_obj = self._resolve_model_path(model_path)
        stem = model_path_obj.with_suffix("")
        self.model_path = str(model_path_obj)
        self.scaler_path = str(stem.with_name(f"{stem.name}_scaler").with_suffix(".pkl"))
        self.data_path = str(stem.with_name(f"{stem.name}_data").with_suffix(".pkl"))

        if autoload_data:
            self.load_price_data()

    def _base_dir(self) -> Path:
        if _django_settings_configured() and getattr(settings, "BASE_DIR", None):
            return Path(settings.BASE_DIR)
        return Path(__file__).resolve().parents[3]

    def _resolve_model_path(self, model_path=None) -> Path:
        configured_path = model_path
        if not configured_path and _django_settings_configured():
            configured_path = (
                (getattr(settings, "AI_SETTINGS", {}) or {})
                .get("MODEL_PATHS", {})
                .get("price_predictor")
            )

        resolved = Path(configured_path or "apps/ai_engine/models/saved_models/price_predictor.pth")
        if not resolved.is_absolute():
            resolved = self._base_dir() / resolved
        if resolved.suffix.lower() != ".pth":
            resolved = resolved.with_suffix(".pth")
        return resolved

    def _dataset_path(self, filename: str) -> Path:
        return self._base_dir() / "dataset" / filename

    def _resolve_flipkart_dataset_path(self) -> Path:
        candidates = [
            self._dataset_path("_flipkart_com-ecommerce__.csv"),
            self._dataset_path("marketing_sample_for_flipkart_com-ecommerce__20191101_20191130__15k_data.csv"),
        ]
        for candidate in candidates:
            if candidate.exists():
                return candidate
        return candidates[0]

    def _load_dataset_frame(self, path: Path) -> Optional[pd.DataFrame]:
        if not path.exists():
            return None
        try:
            return pd.read_csv(path, on_bad_lines="skip")
        except TypeError:
            return pd.read_csv(path)

    def _clean_price_value(self, value) -> Optional[float]:
        cleaned = str(value or "").replace("₹", "").replace("â‚¹", "").replace(",", "").strip()
        if not cleaned:
            return None
        try:
            return float(cleaned)
        except (TypeError, ValueError):
            return None

    def load_price_data(self, amazon_df=None, flipkart_df=None, local_df=None):
        """Load and prepare demo-training data from repo datasets or supplied frames."""
        self.price_data = {}
        try:
            amazon_frame = amazon_df if amazon_df is not None else self._load_dataset_frame(self._dataset_path("amazon.csv"))
            local_frame = local_df if local_df is not None else self._load_dataset_frame(self._dataset_path("local_store_offer_dataset.csv"))
            flipkart_frame = flipkart_df if flipkart_df is not None else self._load_dataset_frame(self._resolve_flipkart_dataset_path())

            if amazon_frame is not None and not amazon_frame.empty:
                self._process_amazon_prices(amazon_frame)
            if local_frame is not None and not local_frame.empty:
                self._process_local_prices(local_frame)
            if flipkart_frame is not None and not flipkart_frame.empty:
                self._process_flipkart_prices(flipkart_frame)

            logger.info("Loaded price data for %s products", len(self.price_data))
        except Exception as exc:
            logger.error("Error loading price data: %s", exc)
        return self.price_data

    def _process_amazon_prices(self, df):
        for _, row in df.iterrows():
            product_id = row.get("product_id", "")
            product_name = row.get("product_name", "")
            current_price = self._clean_price_value(row.get("discounted_price", "₹0"))
            if current_price is None:
                continue

            self.price_data[str(product_id)] = {
                "name": product_name,
                "source": "Amazon",
                "current_price": current_price,
                "historical_prices": self._generate_historical_prices(current_price, product_name),
                "last_updated": datetime.now(),
            }

    def _process_local_prices(self, df):
        for _, row in df.iterrows():
            product_name = row.get("product_name", "")
            store_name = row.get("store_name", "")
            key = f"{store_name}_{product_name}"

            current_price = self._clean_price_value(row.get("offer_price_inr", 0))
            if current_price is None:
                continue

            original_price = self._clean_price_value(row.get("original_price_inr", current_price))
            if original_price is None:
                original_price = current_price

            self.price_data[key] = {
                "name": product_name,
                "store": store_name,
                "source": "Local Store",
                "current_price": current_price,
                "original_price": original_price,
                "historical_prices": self._generate_historical_prices(current_price, product_name, original_price),
                "last_updated": datetime.now(),
            }

    def _process_flipkart_prices(self, df):
        for _, row in df.iterrows():
            product_id = row.get("Uniq Id", "")
            product_name = row.get("Product Title", "")
            current_price = self._clean_price_value(row.get("Price", "0"))
            if current_price is None:
                continue

            mrp = self._clean_price_value(row.get("Mrp", "0"))
            if mrp is None:
                mrp = current_price * 1.2

            self.price_data[str(product_id)] = {
                "name": product_name,
                "source": "Flipkart",
                "current_price": current_price,
                "mrp": mrp,
                "historical_prices": self._generate_historical_prices(current_price, product_name, mrp),
                "last_updated": datetime.now(),
            }

    def _generate_historical_prices(self, current_price, product_name, original_price=None):
        if original_price is None:
            original_price = current_price * np.random.uniform(1.15, 1.45)

        days = 90
        prices = []
        for index in range(days):
            progress = index / max(days - 1, 1)
            noise = np.random.normal(0, max(current_price * 0.015, 0.5))

            if progress < 0.3:
                base_price = original_price * (1 - progress * 0.08)
            elif progress < 0.7:
                base_price = original_price * (0.92 - ((progress - 0.3) * 0.28))
            else:
                base_price = original_price * (0.81 - ((progress - 0.7) * 0.42))

            if np.random.random() < 0.08:
                base_price *= np.random.uniform(0.86, 0.96)

            prices.append(max(base_price + noise, current_price * 0.55))

        prices[-1] = current_price
        return prices

    def _build_sequences(self, values: Sequence[float], sequence_length: int) -> Tuple[np.ndarray, np.ndarray]:
        sequences = []
        targets = []
        if len(values) <= sequence_length:
            return np.array([]), np.array([])

        for index in range(len(values) - sequence_length):
            sequences.append(values[index : index + sequence_length])
            targets.append(values[index + sequence_length])
        return np.array(sequences), np.array(targets)

    def prepare_training_data(self, series_bundle: Optional[dict] = None, sequence_length: Optional[int] = None):
        """
        Backward-compatible data preparation.

        Without arguments it prepares the legacy synthetic dataset bundle.
        With `series_bundle={"series": [...]}` it prepares one direct sequence.
        """
        seq_len = sequence_length or self.sequence_length

        if series_bundle is not None:
            series = [float(value) for value in series_bundle.get("series", []) if value is not None]
            return self._build_sequences(series, seq_len)

        sequences = []
        targets = []

        for data in self.price_data.values():
            prices = data["historical_prices"]
            if len(prices) <= seq_len:
                continue
            product_sequences, product_targets = self._build_sequences(prices, seq_len)
            if len(product_sequences):
                sequences.extend(product_sequences)
                targets.extend(product_targets)

        if not sequences:
            logger.warning("No training data prepared")
            return None, None

        sequences = np.array(sequences)
        targets = np.array(targets).reshape(-1, 1)
        self.scaler = MinMaxScaler(feature_range=(0, 1))
        all_prices = np.concatenate([sequences.flatten(), targets.flatten()]).reshape(-1, 1)
        self.scaler.fit(all_prices)

        sequences_scaled = self.scaler.transform(sequences.reshape(-1, 1)).reshape(sequences.shape)
        targets_scaled = self.scaler.transform(targets).reshape(-1, 1)
        logger.info("Prepared %s training sequences", len(sequences_scaled))
        return sequences_scaled, targets_scaled

    def train(self, epochs=50, batch_size=32):
        """Train the legacy aggregate LSTM model from loaded dataset rows."""
        logger.info("Starting Price Predictor training...")
        try:
            sequences, targets = self.prepare_training_data()
            if sequences is None or len(sequences) == 0:
                logger.error("No training data available")
                return False

            dataset = PriceDataset(sequences, targets)
            dataloader = DataLoader(dataset, batch_size=min(batch_size, len(dataset)), shuffle=True)
            self.model = LSTMPricePredictor(input_size=1).to(self.device)
            criterion = nn.MSELoss()
            optimizer = torch.optim.Adam(self.model.parameters(), lr=0.001)

            self.model.train()
            for epoch in range(max(int(epochs), 1)):
                total_loss = 0.0
                for batch_sequences, batch_targets in dataloader:
                    batch_sequences = batch_sequences.unsqueeze(-1).to(self.device)
                    batch_targets = batch_targets.to(self.device)
                    outputs = self.model(batch_sequences)
                    loss = criterion(outputs, batch_targets)
                    optimizer.zero_grad()
                    loss.backward()
                    optimizer.step()
                    total_loss += float(loss.item())

                if epoch % 10 == 0:
                    logger.info("Epoch %s, Loss: %.6f", epoch, total_loss / max(len(dataloader), 1))

            self.save_model()
            logger.info("Price Predictor training completed successfully")
            return True
        except Exception as exc:
            logger.error("Error during training: %s", exc)
            return False

    def train_model(self, epochs=None, batch_size=None):
        """
        Compatibility wrapper for the older integration layer.
        We avoid expensive eager startup training and only load a saved model when
        present. Live forecasting uses `predict_future_price` directly.
        """
        if self.load_model():
            return True
        logger.info("No saved LSTM price predictor found; using on-demand forecasting.")
        return False

    def _future_dates(self, price_df, days_ahead):
        if price_df is not None and "date" in price_df.columns:
            parsed_dates = pd.to_datetime(price_df["date"], errors="coerce").dropna()
            last_date = parsed_dates.iloc[-1].to_pydatetime() if not parsed_dates.empty else datetime.now()
        else:
            last_date = datetime.now()

        return [(last_date + timedelta(days=index)).strftime("%Y-%m-%d") for index in range(1, days_ahead + 1)]

    def _heuristic_prediction_from_series(self, prices: Iterable[float], days_ahead: int, price_df=None):
        normalized_prices = [float(price) for price in prices if price is not None]
        if not normalized_prices:
            normalized_prices = [0.0]

        current_price = float(normalized_prices[-1])
        recent_prices = normalized_prices[-min(5, len(normalized_prices)) :]
        average_step = 0.0
        if len(recent_prices) > 1:
            deltas = [recent_prices[index] - recent_prices[index - 1] for index in range(1, len(recent_prices))]
            average_step = float(np.mean(deltas))

        predictions = [round(max(current_price + average_step * offset, 0), 2) for offset in range(1, days_ahead + 1)]
        dates = self._future_dates(price_df, days_ahead)
        best_day_to_buy = self._find_best_day_to_buy(predictions, dates) or {
            "date": dates[0] if dates else datetime.now().strftime("%Y-%m-%d"),
            "price": current_price,
            "savings": 0,
        }
        price_drop_probability = (
            sum(1 for price in predictions if price < current_price) / len(predictions)
            if predictions
            else 0.0
        )

        return {
            "predicted_price": predictions[0] if predictions else current_price,
            "predictions": predictions,
            "dates": dates,
            "confidence_intervals": [],
            "trend": self._analyze_trend(predictions) if predictions else "stable",
            "confidence": 0.42,
            "confidence_level": "low",
            "recommendation": self._get_buy_recommendation(price_drop_probability, predictions or [current_price]),
            "potential_savings": max(round(current_price - min(predictions or [current_price]), 2), 0),
            "best_buy_date": best_day_to_buy["date"],
            "best_day_to_buy_details": best_day_to_buy,
            "price_drop_probability": round(price_drop_probability, 4),
            "model_type": "heuristic",
            "sequence_length_used": max(min(len(normalized_prices) - 1, self.sequence_length), 0),
            "training_points": len(normalized_prices),
        }

    def predict_future_price(self, price_df, days_ahead=7):
        """
        Forecast future prices from an in-memory price series using an on-demand LSTM.
        Falls back to a lightweight heuristic when the series is too short.
        """
        if price_df is None or "price" not in price_df.columns:
            return self._heuristic_prediction_from_series([], days_ahead, price_df)

        prices = pd.to_numeric(price_df["price"], errors="coerce").dropna().astype(float).tolist()
        if len(prices) < 5:
            return self._heuristic_prediction_from_series(prices, days_ahead, price_df)

        sequence_length = min(self.sequence_length, max(len(prices) - 2, 2))
        if len(prices) <= sequence_length:
            return self._heuristic_prediction_from_series(prices, days_ahead, price_df)

        try:
            torch.manual_seed(42)
            np.random.seed(42)

            scaler = MinMaxScaler(feature_range=(0, 1))
            scaled_prices = scaler.fit_transform(np.array(prices).reshape(-1, 1)).flatten()
            sequences, targets = self.prepare_training_data({"series": scaled_prices}, sequence_length=sequence_length)
            if len(sequences) < 2:
                return self._heuristic_prediction_from_series(prices, days_ahead, price_df)

            dataset = PriceDataset(sequences, targets.reshape(-1, 1))
            dataloader = DataLoader(dataset, batch_size=min(self.training_batch_size, len(dataset)), shuffle=True)

            model = LSTMPricePredictor(input_size=1).to(self.device)
            criterion = nn.MSELoss()
            optimizer = torch.optim.Adam(model.parameters(), lr=0.001)
            epochs = min(self.training_epochs, 35)

            model.train()
            for _ in range(epochs):
                for batch_sequences, batch_targets in dataloader:
                    batch_sequences = batch_sequences.unsqueeze(-1).to(self.device)
                    batch_targets = batch_targets.to(self.device)
                    outputs = model(batch_sequences)
                    loss = criterion(outputs, batch_targets)
                    optimizer.zero_grad()
                    loss.backward()
                    optimizer.step()

            model.eval()
            with torch.no_grad():
                fitted_sequences = torch.FloatTensor(sequences).unsqueeze(-1).to(self.device)
                fitted_predictions = model(fitted_sequences).cpu().numpy().reshape(-1, 1)
                actual_targets = np.array(targets).reshape(-1, 1)
                fitted_predictions_actual = scaler.inverse_transform(fitted_predictions).flatten()
                actual_targets_actual = scaler.inverse_transform(actual_targets).flatten()
                mae = float(np.mean(np.abs(fitted_predictions_actual - actual_targets_actual)))

                current_sequence = torch.FloatTensor(sequences[-1]).unsqueeze(0).to(self.device)
                predictions_scaled = []
                for _ in range(days_ahead):
                    next_price = model(current_sequence.unsqueeze(-1))
                    next_scaled_value = float(next_price.item())
                    predictions_scaled.append(next_scaled_value)
                    next_tensor = torch.FloatTensor([[next_scaled_value]]).to(self.device)
                    current_sequence = torch.cat([current_sequence[:, 1:], next_tensor], dim=1)

            predictions_actual = scaler.inverse_transform(np.array(predictions_scaled).reshape(-1, 1)).flatten()
            predictions_actual = [round(max(float(value), 0), 2) for value in predictions_actual.tolist()]
            dates = self._future_dates(price_df, days_ahead)
            best_day_to_buy = self._find_best_day_to_buy(predictions_actual, dates) or {
                "date": dates[0] if dates else datetime.now().strftime("%Y-%m-%d"),
                "price": predictions_actual[0] if predictions_actual else prices[-1],
                "savings": 0,
            }

            current_price = float(prices[-1])
            price_drop_probability = (
                sum(1 for value in predictions_actual if value < current_price) / len(predictions_actual)
                if predictions_actual
                else 0.0
            )
            data_factor = min(len(prices) / 20.0, 1.0)
            error_factor = max(0.0, 1.0 - (mae / max(current_price, 1.0)))
            confidence = round(max(0.35, min(0.96, 0.35 + (data_factor * 0.3) + (error_factor * 0.35))), 4)
            interval_margin = max(round(mae, 2), round(np.std(prices[-sequence_length:]) * 0.2, 2), 1.0)
            confidence_intervals = [
                (round(max(value - interval_margin, 0), 2), round(value + interval_margin, 2))
                for value in predictions_actual
            ]

            return {
                "predicted_price": predictions_actual[0] if predictions_actual else current_price,
                "predictions": predictions_actual,
                "dates": dates,
                "confidence_intervals": confidence_intervals,
                "trend": self._analyze_trend(predictions_actual) if predictions_actual else "stable",
                "confidence": confidence,
                "confidence_level": "high" if confidence >= 0.75 else "medium",
                "recommendation": self._get_buy_recommendation(price_drop_probability, predictions_actual or [current_price]),
                "potential_savings": max(round(current_price - min(predictions_actual or [current_price]), 2), 0),
                "best_buy_date": best_day_to_buy["date"],
                "best_day_to_buy_details": best_day_to_buy,
                "price_drop_probability": round(price_drop_probability, 4),
                "model_type": "lstm",
                "sequence_length_used": sequence_length,
                "training_points": len(prices),
                "mae": round(mae, 4),
            }
        except Exception as exc:
            logger.error("Error running LSTM series forecast: %s", exc)
            fallback = self._heuristic_prediction_from_series(prices, days_ahead, price_df)
            fallback["message"] = "LSTM forecast failed, so a heuristic fallback was used."
            return fallback

    def predict_prices(self, product_id, days_ahead=7):
        """Predict future prices for a loaded synthetic dataset product."""
        try:
            if self.model is None and not self.load_model():
                logger.error("Model not available")
                return None

            if product_id not in self.price_data:
                logger.error("Product %s not found", product_id)
                return None

            data = self.price_data[product_id]
            prices = data["historical_prices"]
            if len(prices) < self.sequence_length or self.scaler is None or self.model is None:
                logger.error("Insufficient historical data")
                return None

            input_sequence = prices[-self.sequence_length :]
            input_scaled = self.scaler.transform(np.array(input_sequence).reshape(-1, 1))
            input_tensor = torch.FloatTensor(input_scaled).unsqueeze(0).to(self.device)

            self.model.eval()
            with torch.no_grad():
                predictions = []
                current_sequence = input_tensor.clone()
                for _ in range(days_ahead):
                    next_price = self.model(current_sequence.unsqueeze(-1))
                    predictions.append(next_price.item())
                    next_price_scaled = next_price.unsqueeze(0).unsqueeze(0)
                    current_sequence = torch.cat([current_sequence[:, 1:], next_price_scaled], dim=1)

            predictions_actual = self.scaler.inverse_transform(np.array(predictions).reshape(-1, 1)).flatten()
            future_dates = [(data["last_updated"] + timedelta(days=index + 1)).strftime("%Y-%m-%d") for index in range(days_ahead)]
            confidence_intervals = [(round(pred * 0.95, 2), round(pred * 1.05, 2)) for pred in predictions_actual]

            return {
                "product_id": product_id,
                "product_name": data["name"],
                "current_price": data["current_price"],
                "predictions": predictions_actual.tolist(),
                "dates": future_dates,
                "confidence_intervals": confidence_intervals,
                "trend": self._analyze_trend(predictions_actual),
                "best_day_to_buy": self._find_best_day_to_buy(predictions_actual, future_dates),
            }
        except Exception as exc:
            logger.error("Error predicting prices: %s", exc)
            return None

    def _analyze_trend(self, predictions):
        if len(predictions) < 2:
            return "insufficient_data"
        baseline = predictions[0] if predictions[0] else 1
        price_change = predictions[-1] - predictions[0]
        percent_change = (price_change / baseline) * 100
        if percent_change > 5:
            return "increasing"
        if percent_change < -5:
            return "decreasing"
        return "stable"

    def _find_best_day_to_buy(self, predictions, dates):
        if not predictions:
            return None
        min_price_idx = int(np.argmin(predictions))
        best_price = predictions[min_price_idx]
        best_date = dates[min_price_idx]
        return {
            "date": best_date,
            "price": best_price,
            "savings": predictions[0] - best_price if predictions else 0,
        }

    def predict_price_drop_probability(self, product_id, days_ahead=7):
        prediction_result = self.predict_prices(product_id, days_ahead)
        if not prediction_result:
            return None

        predictions = prediction_result["predictions"]
        current_price = prediction_result["current_price"]
        drop_days = sum(1 for price in predictions if price < current_price)
        probability = drop_days / len(predictions)

        return {
            "product_id": product_id,
            "probability_of_drop": probability,
            "expected_drop_amount": current_price - min(predictions),
            "expected_drop_percentage": ((current_price - min(predictions)) / current_price) * 100 if current_price else 0,
            "recommendation": self._get_buy_recommendation(probability, predictions),
        }

    def _get_buy_recommendation(self, probability, predictions):
        if probability > 0.7:
            return "wait_for_drop"
        if probability > 0.3:
            return "monitor_prices"
        return "buy_now"

    def get_market_insights(self, category=None):
        insights = {
            "total_products": len(self.price_data),
            "price_trends": {},
            "best_deals": [],
            "price_drops_predicted": [],
        }

        for product_id in list(self.price_data.keys())[:10]:
            prediction = self.predict_prices(product_id, 7)
            if not prediction:
                continue
            trend = prediction["trend"]
            insights["price_trends"][product_id] = trend
            if trend == "decreasing":
                drop_prob = self.predict_price_drop_probability(product_id)
                if drop_prob and drop_prob["probability_of_drop"] > 0.5:
                    insights["price_drops_predicted"].append(
                        {
                            "product_id": product_id,
                            "product_name": prediction["product_name"],
                            "probability": drop_prob["probability_of_drop"],
                            "expected_drop": drop_prob["expected_drop_percentage"],
                        }
                    )
        return insights

    def save_model(self):
        try:
            os.makedirs(os.path.dirname(self.model_path), exist_ok=True)
            if self.model:
                torch.save(self.model.state_dict(), self.model_path)
            if self.scaler:
                with open(self.scaler_path, "wb") as handle:
                    pickle.dump(self.scaler, handle)
            with open(self.data_path, "wb") as handle:
                pickle.dump(self.price_data, handle)
            logger.info("Price predictor model saved to %s", self.model_path)
        except Exception as exc:
            logger.error("Error saving model: %s", exc)

    def load_model(self):
        try:
            loaded_model = False
            loaded_scaler = False

            if os.path.exists(self.data_path):
                with open(self.data_path, "rb") as handle:
                    self.price_data = pickle.load(handle)

            if os.path.exists(self.model_path):
                self.model = LSTMPricePredictor().to(self.device)
                self.model.load_state_dict(torch.load(self.model_path, map_location=self.device))
                logger.info("Model loaded from %s", self.model_path)
                loaded_model = True

            if os.path.exists(self.scaler_path):
                with open(self.scaler_path, "rb") as handle:
                    self.scaler = pickle.load(handle)
                loaded_scaler = True

            return loaded_model and loaded_scaler
        except Exception as exc:
            logger.error("Error loading model: %s", exc)
            return False


if __name__ == "__main__":
    predictor = PricePredictor()
    if predictor.train(epochs=20):
        print("Price predictor trained successfully!")
        sample_product_id = list(predictor.price_data.keys())[0] if predictor.price_data else None
        if sample_product_id:
            prediction = predictor.predict_prices(sample_product_id, days_ahead=7)
            if prediction:
                print(f"\nPrice Prediction for {prediction['product_name']}:")
                print(f"Current Price: ₹{prediction['current_price']:.2f}")
                print(f"Trend: {prediction['trend']}")
                best_day = prediction["best_day_to_buy"]
                print(f"Best Day to Buy: {best_day['date']} (₹{best_day['price']:.2f})")
    else:
        print("Model training failed!")
