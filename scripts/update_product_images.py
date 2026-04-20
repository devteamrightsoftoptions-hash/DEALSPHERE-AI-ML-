from apps.core.models import Product
from django.conf import settings
import os

mapping = {
    1377: "smartwatch.png",
    1350: "speaker.png",
    1349: "conditioner.png",
    1348: "salwar_suit.png",
    1359: "notebook.png",
    1369: "jacket.png",
    1374: "oats.png",
    1351: "ac.png",
    1365: "sugar.png",
    1340: "smartphone.png",
    1371: "coffee.png",
    1376: "jeans.png",
}

def update_products():
    count = 0
    # Update specific IDs
    for pid, img in mapping.items():
        try:
            p = Product.objects.get(id=pid)
            p.image_url = f"/media/products/{img}"
            p.save()
            count += 1
            print(f"Updated product {pid}: {p.name}")
        except Product.DoesNotExist:
            print(f"Product {pid} not found")

    # Update others based on keywords to cover more "each products"
    category_map = {
        "smartwatch": "smartwatch.png",
        "watch": "smartwatch.png",
        "speaker": "speaker.png",
        "audio": "speaker.png",
        "conditioner": "conditioner.png",
        "shampoo": "conditioner.png",
        "suit": "salwar_suit.png",
        "ethnic": "salwar_suit.png",
        "notebook": "notebook.png",
        "laptop": "notebook.png",
        "jacket": "jacket.png",
        "coat": "jacket.png",
        "oats": "oats.png",
        "cereal": "oats.png",
        "ac": "ac.png",
        "air conditioner": "ac.png",
        "sugar": "sugar.png",
        "sweetener": "sugar.png",
        "phone": "smartphone.png",
        "smartphone": "smartphone.png",
        "mobile": "smartphone.png",
        "coffee": "coffee.png",
        "beans": "coffee.png",
        "jeans": "jeans.png",
        "denim": "jeans.png",
        "usb": "speaker.png", # Fallback for electronics
        "cable": "speaker.png", # Fallback for electronics
    }

    for keyword, img in category_map.items():
        products = Product.objects.filter(name__icontains=keyword)
        for p in products[:20]: # Overwrite first 20 for each keyword
            p.image_url = f"/media/products/{img}"
            p.save()
            count += 1
    
    print(f"Total products updated: {count}")

if __name__ == "__main__":
    update_products()
