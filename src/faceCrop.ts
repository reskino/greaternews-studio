// Where to cut a photo that is larger than its frame, so that nobody loses a chin or the top of the head and no text
// lies over a mouth. The PC's helper says where the faces are (scripts/faces.py; never whose they are). Without it, or
// when a photo has none, the usual cut stays.

export type FaceBox = { left: number; top: number; right: number; bottom: number }; // parts of the photo, 0…1
export type Size = { w: number; h: number };

const known = new WeakMap<object, { all: FaceBox; main: FaceBox }>();

/** Keeps a photo's faces as the helper gives them: [left, top, right, bottom], largest first. Hair is added on top. */
export function rememberFaces(photo: object, faces: number[][]) {
  const boxes = faces.filter((f) => f.length === 4).map(([l, t, r, b]) => ({
    left: Math.max(0, l - (r - l) * 0.1),
    top: Math.max(0, t - (b - t) * 0.3),
    right: Math.min(1, r + (r - l) * 0.1),
    bottom: Math.min(1, b + (b - t) * 0.05),
  }));
  if (!boxes.length) return;
  const all = boxes.reduce((a, b) => ({
    left: Math.min(a.left, b.left), top: Math.min(a.top, b.top), right: Math.max(a.right, b.right), bottom: Math.max(a.bottom, b.bottom),
  }));
  known.set(photo, { all, main: boxes[0] });
}

/** Moves a cut just enough to show `from`…`to` in `room` (all in pixels of the drawn photo). What doesn't fit goes off
 *  the start first, up to `hair`, then off both ends. */
function moved(offset: number, from: number, to: number, room: number, hair: number): number {
  const excess = to - from - room;
  if (excess > 0) return from + Math.min(excess, hair) + Math.max(0, excess - hair) / 2;
  return Math.min(Math.max(offset, to - room), from);
}

/** How a photo drawn over a whole frame is placed: 0 keeps its left / top edge, 1 its right / bottom one. `usual` is
 *  moved only when it would cut a face or put it under the text, which starts at `clear` (a part of the frame's height). */
export function cutFor(photo: object, size: Size, frame: Size, zoom: number, usual: { x: number; y: number }, clear = 1) {
  const faces = known.get(photo);
  if (!faces || !size.w || !size.h) return usual;
  const cover = Math.max(frame.w / size.w, frame.h / size.h);
  const drawn = { w: size.w * cover * zoom, h: size.h * cover * zoom };
  const room = frame.h * clear;
  // Everybody when they fit (judged at one fixed zoom: a slow push-in must not switch halfway), else the main face.
  const fits = (b: FaceBox) => (b.right - b.left) * size.w * cover * 1.1 <= frame.w * 0.94 && (b.bottom - b.top) * size.h * cover * 1.1 <= room;
  const face = fits(faces.all) ? faces.all : faces.main;
  const side = frame.w * 0.03;
  const edge = frame.h * 0.02;
  const place = (spare: number, part: number, from: number, to: number, space: number, hair: number) =>
    (spare > 0.5 ? Math.min(1, Math.max(0, moved(part * spare, from, to, space, hair) / spare)) : part);
  return {
    x: place(drawn.w - frame.w, usual.x, face.left * drawn.w - side, face.right * drawn.w + side, frame.w, 0),
    y: place(drawn.h - frame.h, usual.y, face.top * drawn.h - edge, face.bottom * drawn.h + edge, room, (face.bottom - face.top) * drawn.h * 0.2),
  };
}
