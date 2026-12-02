#!/usr/bin/env python3
"""Render the current bind QR code (from qr.json) to qr.png.

Run with the bridge venv: venv/bin/python make_qr.py
qrcode_img_content is a liteapp URL; it is encoded into the QR image.
"""
import json
import os
import sys

import qrcode

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
QR_FILE = os.path.join(BASE_DIR, "qr.json")
OUT_FILE = os.path.join(BASE_DIR, "qr.png")

qr = json.load(open(QR_FILE, encoding="utf-8"))
content = qr.get("qrcode_img_content", "")
if not content:
    print("no qrcode_img_content in qr.json; run bridge.py login first")
    sys.exit(1)
img = qrcode.make(content)
img.save(OUT_FILE)
print("saved %s (%dx%d)" % (OUT_FILE, img.size[0], img.size[1]))
