"""Where the faces are in a picture (never whose they are), so that a card or a slide doesn't cut through one or put its
text over a mouth (src/faceCrop.ts does the cutting).

OpenCV's YuNet face finder: offline and free (MIT licence). models/faces keeps its 230 KB file, fetched from OpenCV's
own page the first time and checked.
"""

import hashlib
import os
import threading
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL = os.path.join(ROOT, "models", "faces", "face_detection_yunet_2023mar.onnx")
MODEL_URL = "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx"
MODEL_SHA256 = "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4"
_one_at_a_time = threading.Lock()


def model_file():
    if not os.path.exists(MODEL):
        with urllib.request.urlopen(MODEL_URL, timeout=60) as reply:
            data = reply.read(5_000_000)
        if hashlib.sha256(data).hexdigest() != MODEL_SHA256:
            raise RuntimeError("the face finder's file is not the expected one")
        os.makedirs(os.path.dirname(MODEL), exist_ok=True)
        with open(MODEL + ".part", "wb") as f:
            f.write(data)
        os.replace(MODEL + ".part", MODEL)
    return MODEL


def find_faces(data):
    """The faces in a picture (JPEG or PNG bytes) as [left, top, right, bottom], parts (0 to 1) of its width and height,
    largest first. Faces less than half as tall as the largest one are people in the background: left out."""
    import cv2
    import numpy as np
    picture = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if picture is None:
        return []
    # The finder knows faces of 10 to 300 pixels: a close-up needs the small copy, a small face the larger one.
    for longest in (320, 640):
        h, w = picture.shape[:2]
        scale = min(1.0, longest / max(w, h))
        size = (max(1, round(w * scale)), max(1, round(h * scale)))
        with _one_at_a_time:
            finder = cv2.FaceDetectorYN.create(model_file(), "", size, score_threshold=0.8)
            _count, found = finder.detect(cv2.resize(picture, size, interpolation=cv2.INTER_AREA))
        if found is not None and len(found):
            boxes = sorted(([x / size[0], y / size[1], (x + fw) / size[0], (y + fh) / size[1]]
                            for x, y, fw, fh in (map(float, row[:4]) for row in found)), key=lambda b: b[1] - b[3])
            tallest = boxes[0][3] - boxes[0][1]
            return [[round(min(1.0, max(0.0, v)), 4) for v in b] for b in boxes if b[3] - b[1] >= tallest / 2][:12]
    return []


if __name__ == "__main__":
    import sys
    for path in sys.argv[1:]:
        with open(path, "rb") as f:
            print(path, find_faces(f.read()))
