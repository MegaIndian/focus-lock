"""Draws the app icon (a padlock on T3 blue) into packaging/focuslock.ico. Needs Pillow; run by the build."""
from pathlib import Path

from PIL import Image, ImageDraw

S = 256
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle([8, 8, S - 8, S - 8], radius=56, fill=(52, 107, 241, 255))
# shackle
d.rounded_rectangle([78, 46, 178, 150], radius=50, outline=(255, 255, 255, 255), width=22)
# body
d.rounded_rectangle([58, 116, 198, 214], radius=20, fill=(255, 255, 255, 255))
# keyhole
d.ellipse([114, 142, 142, 170], fill=(52, 107, 241, 255))
d.rounded_rectangle([122, 158, 134, 192], radius=5, fill=(52, 107, 241, 255))
out = Path(__file__).with_name("focuslock.ico")
img.save(out, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print(out)
