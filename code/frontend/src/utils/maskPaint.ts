/**
 * Brush and eraser geometry for the review canvas.
 *
 * A stroke is painted onto a bitmap that has the mask's own shape, the bitmap is
 * traced back into closed rings in normalized [0, 1] coordinates, and those rings
 * are what gets stored. Working on a raster rather than on the polygons keeps the
 * maths trivial and handles the awkward cases for free: a brush across two parts
 * joins them, an eraser through the middle of a mask leaves a hole, and an
 * eraser that cuts a part in two produces two rings.
 *
 * The grid is capped at `MASK_GRID_LONG_SIDE` cells along the long side. That is
 * finer than any on-screen mask (a brush stroke is at least a couple of screen
 * pixels) and coarse enough that a whole-object retrace stays cheap while an
 * inspector drags.
 *
 * Holes follow the rule the renderer uses: every ring of one object is filled
 * with the nonzero rule, so the outer boundaries and the holes come out with
 * opposite orientation and a stored hole stays a hole after the next stroke.
 */

import type { DefectClass, MaskRing } from '@/types/api'

/** Mirrors `MAX_RING_VERTICES` in `backend/app/schemas/defect.py`. */
export const MAX_RING_VERTICES = 2_000
/** Mirrors `MAX_MASK_RINGS` in `backend/app/schemas/defect.py`. */
export const MAX_MASK_RINGS = 50

export const MASK_GRID_LONG_SIDE = 1024

export type PaintMode = 'brush' | 'erase'

export interface PaintStroke {
  mode: PaintMode
  /** Pointer path in normalized [0, 1] frame coordinates. One point is a dab. */
  points: readonly { x: number; y: number }[]
  /** Brush diameter as a fraction of the frame width. */
  widthNorm: number
  /** Frame width divided by frame height, i.e. the aspect the points live in. */
  ratio: number
}

/**
 * What a drag on the photo does right now. `null` means the photo is only
 * viewed: clicks select masks and nothing is written.
 */
export interface PaintSettings {
  mode: PaintMode
  /** Brush diameter as a fraction of the frame width. */
  widthNorm: number
  /** Class of the mask a brush stroke starts. Ignored by the eraser. */
  defectClass: DefectClass
}

export interface PaintResult {
  /** The object's new rings. Empty when the stroke removed everything. */
  rings: MaskRing[]
  /**
   * False when the stroke left every cell as it was. An eraser passed over an
   * object it does not touch must not rewrite that object's geometry.
   */
  changed: boolean
  /** True when the result cannot be stored within the backend's limits. */
  tooComplex: boolean
}

interface Grid {
  width: number
  height: number
}

/** Cell dimensions for a frame of the given aspect ratio. */
export function gridFor(ratio: number): Grid {
  const safe = Number.isFinite(ratio) && ratio > 0 ? ratio : 4 / 3
  if (safe >= 1) {
    return {
      width: MASK_GRID_LONG_SIDE,
      height: Math.max(1, Math.round(MASK_GRID_LONG_SIDE / safe)),
    }
  }
  return {
    width: Math.max(1, Math.round(MASK_GRID_LONG_SIDE * safe)),
    height: MASK_GRID_LONG_SIDE,
  }
}

/**
 * Apply one stroke to an object's rings and return the rings that replace them.
 *
 * Rasterize, paint, trace. The rasterization fills every existing ring in a
 * single nonzero path, so a hole that an earlier edit made is still a hole.
 */
export function paintStroke(rings: readonly MaskRing[], stroke: PaintStroke): PaintResult {
  const grid = gridFor(stroke.ratio)
  const canvas = document.createElement('canvas')
  canvas.width = grid.width
  canvas.height = grid.height
  const ctx = canvas.getContext('2d', { willReadFrequently: true })
  if (!ctx) throw new Error('2D canvas is not available')

  ctx.clearRect(0, 0, grid.width, grid.height)
  fillRings(ctx, rings, grid)
  const before = readCells(ctx, grid)
  strokeOnto(ctx, stroke, grid)
  const after = readCells(ctx, grid)

  let changed = false
  for (let cell = 0; cell < after.length; cell += 1) {
    if (after[cell] !== before[cell]) {
      changed = true
      break
    }
  }
  if (!changed) return { rings: [...rings], changed: false, tooComplex: false }

  const traced = traceBitmap(after, grid.width, grid.height)
  if (traced.length > MAX_MASK_RINGS) return { rings: [], changed: true, tooComplex: true }

  const normalized = traced.map((ring) =>
    ring.map((point) => ({ x: point.x / grid.width, y: point.y / grid.height })),
  )
  return { rings: normalized, changed: true, tooComplex: false }
}

/**
 * Whether a point lies inside a set of rings, by the even-odd rule.
 *
 * Holes are rings inside the outline, so each crossing toggles the answer and a
 * point in a hole comes out outside. Used to find the object a brush stroke
 * starts on.
 */
export function containsPoint(rings: readonly MaskRing[], point: { x: number; y: number }): boolean {
  let inside = false
  for (const ring of rings) {
    for (let index = 0, previous = ring.length - 1; index < ring.length; previous = index++) {
      const a = ring[index]!
      const b = ring[previous]!
      const crosses = a.y > point.y !== b.y > point.y
      if (crosses && point.x < ((b.x - a.x) * (point.y - a.y)) / (b.y - a.y) + a.x) {
        inside = !inside
      }
    }
  }
  return inside
}

/** Which cells of the grid are filled, one byte per cell in row order. */
function readCells(ctx: CanvasRenderingContext2D, grid: Grid): Uint8Array {
  const pixels = ctx.getImageData(0, 0, grid.width, grid.height).data
  const cells = new Uint8Array(grid.width * grid.height)
  for (let cell = 0; cell < cells.length; cell += 1) {
    cells[cell] = pixels[cell * 4 + 3]! >= 128 ? 1 : 0
  }
  return cells
}

function fillRings(ctx: CanvasRenderingContext2D, rings: readonly MaskRing[], grid: Grid): void {
  const drawable = rings.filter((ring) => ring.length >= 3)
  if (drawable.length === 0) return
  ctx.beginPath()
  for (const ring of drawable) {
    ring.forEach((point, index) => {
      const x = point.x * grid.width
      const y = point.y * grid.height
      if (index === 0) ctx.moveTo(x, y)
      else ctx.lineTo(x, y)
    })
    ctx.closePath()
  }
  ctx.fillStyle = '#000'
  ctx.fill('nonzero')
}

function strokeOnto(ctx: CanvasRenderingContext2D, stroke: PaintStroke, grid: Grid): void {
  if (stroke.points.length === 0) return
  // The brush width is a fraction of the frame width, so it is the same
  // fraction of the grid's width whatever size the photo is shown at.
  const diameter = Math.max(1, stroke.widthNorm * grid.width)
  const points = stroke.points.map((point) => ({
    x: point.x * grid.width,
    y: point.y * grid.height,
  }))

  ctx.globalCompositeOperation = stroke.mode === 'erase' ? 'destination-out' : 'source-over'
  ctx.fillStyle = '#000'
  ctx.strokeStyle = '#000'
  ctx.lineWidth = diameter
  ctx.lineCap = 'round'
  ctx.lineJoin = 'round'

  if (points.length === 1) {
    const dab = points[0]!
    ctx.beginPath()
    ctx.arc(dab.x, dab.y, diameter / 2, 0, Math.PI * 2)
    ctx.fill()
  } else {
    ctx.beginPath()
    points.forEach((point, index) => {
      if (index === 0) ctx.moveTo(point.x, point.y)
      else ctx.lineTo(point.x, point.y)
    })
    ctx.stroke()
  }
  ctx.globalCompositeOperation = 'source-over'
}

// ----------------------------------------------------------------- tracing

interface Point {
  x: number
  y: number
}

interface BoundaryEdge {
  sx: number
  sy: number
  ex: number
  ey: number
  used: boolean
}

/**
 * Trace the boundary of every filled region of a bitmap into closed rings.
 *
 * Each filled cell contributes a directed unit edge for every side that touches
 * an empty cell, oriented so the filled cell is on the same side of every edge.
 * Linking those edges head to tail gives the outline of each connected region and
 * of each hole in it; the consistent orientation is what lets the nonzero rule
 * tell them apart. Where two filled cells touch only at a corner, the edges
 * meet at a vertex with two outgoing choices; taking the first unused one still
 * yields valid closed loops, and the corner is a touch point, not an overlap.
 *
 * The output is in grid-cell corner coordinates and is simplified with
 * Ramer-Douglas-Peucker, so a staircase of pixels becomes a short polygon that
 * stays within about half a cell of the true edge.
 */
export function traceBitmap(bits: Uint8Array, width: number, height: number): Point[][] {
  const filled = (x: number, y: number): boolean =>
    x >= 0 && y >= 0 && x < width && y < height && bits[y * width + x] === 1

  const vertexKey = (x: number, y: number): number => y * (width + 1) + x
  const outgoing = new Map<number, BoundaryEdge[]>()
  const edges: BoundaryEdge[] = []

  const addEdge = (sx: number, sy: number, ex: number, ey: number): void => {
    const edge: BoundaryEdge = { sx, sy, ex, ey, used: false }
    edges.push(edge)
    const key = vertexKey(sx, sy)
    const list = outgoing.get(key)
    if (list) list.push(edge)
    else outgoing.set(key, [edge])
  }

  for (let y = 0; y < height; y += 1) {
    for (let x = 0; x < width; x += 1) {
      if (!filled(x, y)) continue
      if (!filled(x, y - 1)) addEdge(x, y, x + 1, y)
      if (!filled(x + 1, y)) addEdge(x + 1, y, x + 1, y + 1)
      if (!filled(x, y + 1)) addEdge(x + 1, y + 1, x, y + 1)
      if (!filled(x - 1, y)) addEdge(x, y + 1, x, y)
    }
  }

  const rings: Point[][] = []
  for (const start of edges) {
    if (start.used) continue
    const loop: Point[] = []
    let edge: BoundaryEdge | undefined = start
    while (edge && !edge.used) {
      edge.used = true
      loop.push({ x: edge.sx, y: edge.sy })
      const next: BoundaryEdge[] = outgoing.get(vertexKey(edge.ex, edge.ey)) ?? []
      edge = next.find((candidate: BoundaryEdge) => !candidate.used)
    }
    if (loop.length >= 3) rings.push(simplifyClosed(removeCollinear(loop)))
  }
  return rings
}

/** Drop vertices that lie on the straight line between their neighbours. */
function removeCollinear(loop: Point[]): Point[] {
  const kept: Point[] = []
  const count = loop.length
  for (let index = 0; index < count; index += 1) {
    const previous = loop[(index - 1 + count) % count]!
    const current = loop[index]!
    const next = loop[(index + 1) % count]!
    const cross =
      (current.x - previous.x) * (next.y - current.y) -
      (current.y - previous.y) * (next.x - current.x)
    if (cross !== 0) kept.push(current)
  }
  return kept.length >= 3 ? kept : loop
}

/**
 * Simplify a closed loop, loosening the tolerance until it fits the backend's
 * per-ring vertex limit. A loop that needs more than the limit at half a cell of
 * tolerance is still stored, just rougher; it never exceeds the limit.
 */
function simplifyClosed(loop: Point[]): Point[] {
  let tolerance = 0.5
  let result = simplifyOnce(loop, tolerance)
  while (result.length > MAX_RING_VERTICES && tolerance < 1_000) {
    tolerance *= 2
    result = simplifyOnce(loop, tolerance)
  }
  return result
}

function simplifyOnce(loop: Point[], tolerance: number): Point[] {
  if (loop.length <= 3) return loop
  // Split the loop at its vertex furthest from the first, so the two halves are
  // open polylines that RDP can handle without losing the closing edge.
  const origin = loop[0]!
  let far = 0
  let farDistance = -1
  for (let index = 1; index < loop.length; index += 1) {
    const distance = squaredDistance(origin, loop[index]!)
    if (distance > farDistance) {
      farDistance = distance
      far = index
    }
  }
  const first = rdp(loop.slice(0, far + 1), tolerance)
  const second = rdp([...loop.slice(far), origin], tolerance)
  const simplified = [...first.slice(0, -1), ...second.slice(0, -1)]
  return simplified.length >= 3 ? simplified : loop
}

/** Ramer-Douglas-Peucker on an open polyline, iterative to keep the stack flat. */
function rdp(points: Point[], tolerance: number): Point[] {
  if (points.length <= 2) return points
  const keep = new Uint8Array(points.length)
  keep[0] = 1
  keep[points.length - 1] = 1
  const stack: [number, number][] = [[0, points.length - 1]]

  while (stack.length > 0) {
    const [from, to] = stack.pop()!
    let worst = -1
    let worstDistance = 0
    for (let index = from + 1; index < to; index += 1) {
      const distance = perpendicularDistance(points[index]!, points[from]!, points[to]!)
      if (distance > worstDistance) {
        worstDistance = distance
        worst = index
      }
    }
    if (worst !== -1 && worstDistance > tolerance) {
      keep[worst] = 1
      stack.push([from, worst], [worst, to])
    }
  }

  return points.filter((_, index) => keep[index] === 1)
}

function squaredDistance(a: Point, b: Point): number {
  const dx = a.x - b.x
  const dy = a.y - b.y
  return dx * dx + dy * dy
}

function perpendicularDistance(point: Point, from: Point, to: Point): number {
  const dx = to.x - from.x
  const dy = to.y - from.y
  const length = Math.hypot(dx, dy)
  if (length === 0) return Math.hypot(point.x - from.x, point.y - from.y)
  return Math.abs(dy * point.x - dx * point.y + to.x * from.y - to.y * from.x) / length
}
