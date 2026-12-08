export const trialBatchId = '1e877c18-297a-4036-9f33-c5c644adf31e'

const JPEG_COLOR_TOLERANCE = 12

/** The input covers only the existing blue box, at original pixel resolution. */
export function scanTechnicalRows({data, width, height}: ImageData): number[] | null {
  if (width < 1 || height < 1) return null

  // Use the median color of the two narrow side bands as the background.
  // Skip fully transparent pixels when sampling; they cannot contain visible ink.
  const side = Math.max(1, Math.round(width * .02))
  const channels = Array.from({length: 3}, () => new Uint32Array(256))
  const sampleWidth = Math.min(width, 2 * side)
  let samples = 0
  for (let y = 0; y < height; y++) {
    for (let j = 0; j < sampleWidth; j++) {
      const x = j < side ? j : width - sampleWidth + j
      const i = 4 * (y * width + x)
      if (!data[i + 3]) continue
      for (let c = 0; c < 3; c++) channels[c][data[i + c]]++
      samples++
    }
  }
  if (!samples) return null
  const [red, green, blue] = channels.map(histogram => {
    let count = 0
    return histogram.findIndex(value => (count += value) >= Math.ceil(samples / 2))
  })

  let left = width, right = 0, top = height, bottom = 0
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const i = 4 * (y * width + x)
      if (!data[i + 3] || Math.max(
        Math.abs(data[i] - red), Math.abs(data[i + 1] - green), Math.abs(data[i + 2] - blue),
      ) <= JPEG_COLOR_TOLERANCE) continue
      // A single differing pixel makes this a foreground row. Separate marks
      // are kept; no width, continuity or overlap with the Paddle box is required.
      left = Math.min(left, x)
      right = Math.max(right, x + 1)
      top = Math.min(top, y)
      bottom = y + 1
    }
  }
  return bottom > top ? [left, top, right, bottom] : null
}

export function scanTechnicalBlueBox(image: HTMLImageElement, blue: number[]): number[] | null {
  const [left, top, right, bottom] = blue
  const canvas = document.createElement('canvas')
  canvas.width = right - left
  canvas.height = bottom - top
  const context = canvas.getContext('2d')
  if (!context) throw new Error('浏览器无法读取原图像素')
  context.drawImage(image, left, top, canvas.width, canvas.height, 0, 0, canvas.width, canvas.height)
  const box = scanTechnicalRows(context.getImageData(0, 0, canvas.width, canvas.height))
  return box?.map((value, index) => value + (index % 2 ? top : left)) ?? null
}
