# -*- coding: utf-8 -*-
"""Quiddre Fetch 图标：2D 平面，存储卡 + 艺术字 Q（深底、无渐变）"""
from PIL import Image, ImageDraw, ImageFont

S = 1024
BG = (14, 17, 22, 255)
CARD = (233, 238, 245, 255)
PIN = (188, 201, 216, 255)
ACC = (63, 176, 255, 255)
ACC2 = (23, 132, 214, 255)

im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(im)

# 深色圆角底
d.rounded_rectangle([0, 0, S - 1, S - 1], radius=170, fill=BG)

# 存储卡（横放，SD 卡比例 32:24）
x0, y0, x1, y1 = 152, 244, 872, 784
d.rounded_rectangle([x0, y0, x1, y1], radius=40, fill=CARD)
# 右上角缺口
d.polygon([(792, y0 - 2), (x1 + 2, y0 - 2), (x1 + 2, y0 + 78)], fill=BG)
# 顶部触点（8 条）
for i in range(8):
    px = x0 + 96 + i * 66
    d.rectangle([px, y0 + 40, px + 44, y0 + 92], fill=PIN)
    d.rectangle([px + 9, y0 + 40, px + 35, y0 + 52], fill=CARD)

# 艺术字 Q
font = ImageFont.truetype("C:/Windows/Fonts/ariblk.ttf", 420)
q = "Q"
bbox = d.textbbox((0, 0), q, font=font)
qw, qh = bbox[2] - bbox[0], bbox[3] - bbox[1]
qx = x0 + (x1 - x0 - qw) // 2 - bbox[0]
qy = y0 + 116 - bbox[1] + 8
d.text((qx, qy), q, font=font, fill=ACC)

# 左下扫描光点
for i, r in enumerate((10, 8, 6)):
    cx = x0 + 64 + i * 38
    d.ellipse([cx - r, y1 - 62 - r, cx + r, y1 - 62 + r], fill=ACC2)

im.save("quiddre_fetch_icon.png")
im.save("quiddre_fetch.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                                    (64, 64), (128, 128), (256, 256)])
im.resize((256, 256), Image.LANCZOS).save("quiddre_fetch.png")
im.resize((48, 48), Image.LANCZOS).save("quiddre_fetch_48.png")
print("icon ok")
