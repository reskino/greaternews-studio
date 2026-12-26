// What a picture's own pixels say about it, where its name says nothing: is it a drawing (a crest, a logo, a map), and
// is it a night picture? Both come after a real, bright photo on a card; neither is ever refused for it.

export type Pixels = { data: ArrayLike<number>; width: number; height: number }; // RGBA, as a canvas gives them

/** A drawing has see-through parts or large areas of one flat colour. Measured on December 2026 cards: the police crest
 *  ("Ghana_Police.png") is 81% see-through, a map has 52% identical neighbours, a photo saved as .png 8%. */
export function drawnPixels(parts: Pixels[]): boolean {
  let all = 0;
  let clear = 0;
  let pairs = 0;
  let alike = 0;
  for (const { data, width, height } of parts) {
    for (let y = 0; y < height; y += 1) {
      for (let x = 0; x < width; x += 1) {
        const i = (y * width + x) * 4;
        all += 1;
        if (data[i + 3] < 250) clear += 1;
        if (x + 1 === width) continue;
        pairs += 1;
        if (data[i] === data[i + 4] && data[i + 1] === data[i + 5] && data[i + 2] === data[i + 6]) alike += 1;
      }
    }
  }
  return clear > all * 0.05 || alike > pairs * 0.3;
}

/** A night picture is dark on average and has hardly a bright spot. Of 45 library photos on December 2026 cards this
 *  finds three cities at night and a satellite picture, and no portrait. */
export function nightPixels({ data }: Pixels): boolean {
  const count = data.length / 4;
  let sum = 0;
  let bright = 0;
  for (let i = 0; i < data.length; i += 4) {
    const light = 0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2];
    sum += light;
    if (light > 110) bright += 1;
  }
  return count > 0 && sum / count < 80 && bright < count * 0.15;
}

function read(image: HTMLImageElement, size: number, parts: { x: number; y: number; w: number; h: number }[]): Pixels[] {
  const canvas = document.createElement('canvas');
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext('2d', { willReadFrequently: true });
  if (!ctx) return [];
  try {
    return parts.map(({ x, y, w, h }) => {
      ctx.clearRect(0, 0, size, size);
      ctx.drawImage(image, x, y, w, h, 0, 0, size, size);
      return ctx.getImageData(0, 0, size, size);
    });
  } catch {
    return []; // a picture the browser doesn't let us read: judged by its name only
  }
}

/** For files that can be either (.png, .gif, .webp): 25 small squares at full size, so that neighbours stay neighbours. */
export function looksDrawn(image: HTMLImageElement, url: string): boolean {
  if (!/\.(png|gif|webp)$/i.test(url.split(/[?#]/)[0])) return false;
  const size = 40;
  const { naturalWidth: w, naturalHeight: h } = image;
  if (w < size || h < size) return false;
  const steps = [0, 0.25, 0.5, 0.75, 1];
  return drawnPixels(read(image, size, steps.flatMap((sy) => steps.map((sx) => (
    { x: Math.floor((w - size) * sx), y: Math.floor((h - size) * sy), w: size, h: size })))));
}

export function isNightPicture(image: HTMLImageElement): boolean {
  const [whole] = read(image, 96, [{ x: 0, y: 0, w: image.naturalWidth, h: image.naturalHeight }]);
  return Boolean(whole) && nightPixels(whole);
}
