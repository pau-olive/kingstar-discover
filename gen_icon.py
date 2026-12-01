"""Generate KingStar Discover icon (.ico)"""
import os
from PIL import Image, ImageDraw, ImageFont

sizes = [16, 32, 48, 64, 128, 256]
images = []

for sz in sizes:
    img = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # Rounded-square background
    pad = max(1, sz // 16)
    r = sz // 5
    d.rounded_rectangle([pad, pad, sz - pad - 1, sz - pad - 1], radius=r, fill=(59, 91, 219))
    # Inner accent circle
    inner = sz // 3
    d.ellipse([inner, inner, sz - inner, sz - inner], fill=(30, 58, 138))
    # KS text
    try:
        font = ImageFont.truetype("arial.ttf", max(8, sz // 3))
    except Exception:
        font = ImageFont.load_default()
    text = "KS"
    bbox = d.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    tx = (sz - tw) // 2
    ty = (sz - th) // 2 - bbox[1]
    d.text((tx, ty), text, fill=(255, 255, 255), font=font)
    images.append(img)

ico_path = os.path.join(os.path.dirname(__file__), "assets", "kingstar.ico")
os.makedirs(os.path.dirname(ico_path), exist_ok=True)
images[-1].save(ico_path, format="ICO", sizes=[(s, s) for s in sizes], append_images=images[:-1])
print(f"Icon saved: {ico_path} ({os.path.getsize(ico_path)} bytes)")
