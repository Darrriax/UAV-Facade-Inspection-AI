<script setup lang="ts">
/**
 * A UAV frame with defect masks drawn over it.
 *
 * **Why the mask stays aligned.** The model emits polygons in normalized [0, 1]
 * coordinates, so the SVG uses `viewBox="0 0 1 1"` with
 * `preserveAspectRatio="none"` and the raw points as vertices - the SVG
 * transform does the scaling. That is only correct while the box it fills has
 * the *frame's* aspect ratio, so this component guarantees that instead of
 * trusting its caller:
 *
 * * `fit="width"`: the box is full width with `aspect-ratio` taken from the
 *   frame's own `naturalWidth/naturalHeight`.
 * * `fit="contain"` (the reviewer): a ResizeObserver measures the available
 *   space and sizes the box in pixels, which is the one reliable way to fit a
 *   fixed-ratio box inside a box. CSS alone cannot do it without either
 *   cropping or stretching, and stretching is precisely the bug that would
 *   slide every mask off its defect. The observed element is the *host*, whose
 *   size comes from the caller's layout, so the measurement cannot feed back
 *   into itself.
 *
 * **The annotated view is a mask, not four dark rectangles.** `dim` paints one
 * scrim over the whole photo with an SVG `<mask>` that punches the defect shapes
 * out of it, so the masks read as windows onto the untouched frame while
 * everything around them is dimmed - which is what makes a thin crack visible
 * instead of merely outlined.
 *
 * **Clicking a mask selects it.** While the masks are on screen a click on a
 * shape reports the object it belongs to (`focus`), which is how the canvas and
 * the panel keep pointing at the same finding; the canvas itself changes no
 * data.
 *
 * `vector-effect="non-scaling-stroke"` keeps outlines a constant screen width,
 * so a mask is legible on a 400 px thumbnail and in a full-height panel alike.
 *
 * Loading, failure and "no object key at all" are three distinct states and all
 * of them keep the box's footprint, so the surrounding layout never reflows
 * while a frame is fetched - or when a signed URL has expired.
 */

import { computed, onBeforeUnmount, onMounted, ref, useId, watch } from 'vue'
import { useI18n } from 'vue-i18n'

import AppSpinner from '@/components/AppSpinner.vue'
import { defectClassStyle, type MaskShape } from '@/utils/defects'
import type { PaintSettings, PaintStroke } from '@/utils/maskPaint'

const props = withDefaults(
  defineProps<{
    /** Signed URL of the frame; null when the row has no stored object key. */
    src: string | null
    /**
     * Original-resolution URL to retry with when the preview derivative is
     * missing (a legacy frame that has not been backfilled). Null disables the
     * fallback, which is what callers that already pass an original want.
     */
    fallbackSrc?: string | null
    /** Masks to draw, in normalized [0, 1] coordinates. */
    shapes?: MaskShape[]
    alt?: string
    /** Caption used when there is no image to show at all. */
    emptyLabel?: string
    fit?: 'width' | 'contain'
    /** Scrim the photo outside the masks (the annotated view). */
    dim?: boolean
    /** Turns the photo into a drawing surface while set. */
    paint?: PaintSettings | null
  }>(),
  {
    shapes: () => [],
    fallbackSrc: null,
    alt: '',
    emptyLabel: '',
    fit: 'width',
    dim: false,
    paint: null,
  },
)

const { t } = useI18n()

/**
 * The `emptyLabel` prop is optional because a caller may not have one to give;
 * the fallback is resolved here rather than as a prop default, which cannot
 * reach the catalogue (defaults are evaluated before `useI18n` is available and
 * would be frozen for the life of the component, so a language switch would
 * leave it behind).
 */
const emptyCaption = computed(() => props.emptyLabel || t('inspector.workspace.canvas.noPreview'))

const ERASE_COLOR = '#fb7185'

const emit = defineEmits<{
  /** The object the user clicked on the photo. */
  focus: [shape: MaskShape]
  /** A finished drag while `paint` is set, in frame coordinates. */
  paint: [stroke: PaintStroke]
}>()

type LoadStatus = 'loading' | 'ready' | 'failed'

const status = ref<LoadStatus>('loading')
/** Whether the preview URL failed and the original is now being tried. */
const previewFailed = ref(false)
/** The URL the `<img>` actually requests, which may be the fallback. */
const displaySrc = computed(() =>
  previewFailed.value ? props.fallbackSrc ?? props.src : props.src,
)
/** The frame's own pixel size, known only after it loads. */
const natural = ref<{ width: number; height: number } | null>(null)
const host = ref<HTMLElement | null>(null)
/** Fitted box in CSS pixels, used by `fit="contain"`. */
const fitted = ref<{ width: string; height: string } | null>(null)

let observer: ResizeObserver | null = null

/** Unique per instance: two canvases on one page must not share a mask id. */
const uid = useId().replace(/[^a-zA-Z0-9_-]/g, '')
const maskId = `mask-dim-${uid}`

const FALLBACK_RATIO = '4 / 3'

/**
 * The box that the image *and* the SVG fill - always the frame's ratio.
 *
 * Both branches return the same keys on purpose: a union of different shapes is
 * normalised by TypeScript into optional properties, which then no longer
 * satisfies an index signature, and `height: auto` plus `aspect-ratio` is what
 * the width mode wants anyway.
 */
const mediaStyle = computed<Record<string, string>>(() => {
  // Before the frame loads (and always in `width` mode) the ratio falls back to
  // 4:3, which is what the UAV camera shoots: no layout jump for the common case.
  const ratio = natural.value ? `${natural.value.width} / ${natural.value.height}` : FALLBACK_RATIO

  if (props.fit === 'contain' && fitted.value) {
    return { width: fitted.value.width, height: fitted.value.height, aspectRatio: ratio }
  }
  return { width: '100%', height: 'auto', aspectRatio: ratio }
})

function measure(): void {
  if (props.fit !== 'contain') return
  const element = host.value
  const size = natural.value
  if (!element || !size) return

  const availableWidth = element.clientWidth
  const availableHeight = element.clientHeight
  if (availableWidth <= 0 || availableHeight <= 0) return

  const scale = Math.min(availableWidth / size.width, availableHeight / size.height)
  fitted.value = {
    width: `${Math.round(size.width * scale)}px`,
    height: `${Math.round(size.height * scale)}px`,
  }
}

onMounted(() => {
  if (props.fit !== 'contain' || typeof ResizeObserver === 'undefined') return
  observer = new ResizeObserver(measure)
  if (host.value) observer.observe(host.value)
})

onBeforeUnmount(() => observer?.disconnect())

watch(
  () => props.src,
  () => {
    // A new URL means a new frame: drop the old measurements so the box cannot
    // keep the previous frame's ratio.
    status.value = 'loading'
    previewFailed.value = false
    natural.value = null
    fitted.value = null
  },
)

function onLoad(event: Event): void {
  const image = event.target as HTMLImageElement
  if (image.naturalWidth > 0 && image.naturalHeight > 0) {
    natural.value = { width: image.naturalWidth, height: image.naturalHeight }
  }
  status.value = 'ready'
  measure()
}

/**
 * A 404 on a legacy frame's preview should show the frame, not an error.
 *
 * Retry once with the original; if that also fails, leave the explicit failed
 * state so the user knows the signed URL is broken rather than the frame being
 * empty.
 */
function onImageError(): void {
  if (!previewFailed.value && props.fallbackSrc && props.fallbackSrc !== props.src) {
    previewFailed.value = true
    status.value = 'loading'
    return
  }
  status.value = 'failed'
}

/**
 * Shapes with something to draw: fewer than three points is not a polygon, and a
 * mask whose every part was degenerate is not a shape. An object that is several
 * connected regions is drawn as several polygons of the same colour, which is
 * what keeps a split mask from being closed across the gap between parts.
 */
const drawable = computed(() =>
  props.shapes
    .map((shape) => ({
      ...shape,
      rings: shape.rings.filter((ring) => ring.length >= 3),
    }))
    .filter((shape) => shape.rings.length > 0),
)

/**
 * One path for a whole object, so its rings fill with the even-odd rule.
 *
 * An erase that leaves a hole produces the outer boundary and the hole's own
 * ring. Drawn as separate polygons the hole would fill in; as one path with
 * even-odd fill it stays open, the same rule `containsPoint` uses.
 */
function pathOf(rings: { x: number; y: number }[][]): string {
  return rings
    .map((ring) => `M${ring.map((point) => `${point.x},${point.y}`).join(' L')} Z`)
    .join(' ')
}

function onShapeClick(shape: MaskShape): void {
  emit('focus', shape)
}

// ------------------------------------------------------------------ painting

/**
 * Painting is a pointer drag that is recorded here and committed on release.
 *
 * Only the pointer path is kept while the drag is in progress. The points are
 * normalized to the photo, so the stroke survives any resize, and the raster
 * work happens once, in the parent, when the stroke is complete.
 */
const surface = ref<HTMLElement | null>(null)
const live = ref<{ x: number; y: number }[]>([])
/** Pointer position in CSS pixels relative to the photo; null when outside. */
const cursor = ref<{ x: number; y: number } | null>(null)
let drawing = false

const painting = computed(
  () => props.paint !== null && status.value === 'ready' && natural.value !== null,
)

/** Pixels of the photo are the only space the stroke is recorded in. */
function pointerInPhoto(event: PointerEvent): { x: number; y: number } | null {
  const element = surface.value
  if (!element) return null
  const rect = element.getBoundingClientRect()
  if (rect.width <= 0 || rect.height <= 0) return null
  return {
    x: Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width)),
    y: Math.min(1, Math.max(0, (event.clientY - rect.top) / rect.height)),
  }
}

function onPointerDown(event: PointerEvent): void {
  if (!painting.value || event.button !== 0) return
  const point = pointerInPhoto(event)
  if (!point) return
  event.preventDefault()
  surface.value?.setPointerCapture(event.pointerId)
  drawing = true
  live.value = [point]
}

function onPointerMove(event: PointerEvent): void {
  const element = surface.value
  if (!element) return
  const rect = element.getBoundingClientRect()
  cursor.value = { x: event.clientX - rect.left, y: event.clientY - rect.top }
  if (!drawing) return

  const point = pointerInPhoto(event)
  if (!point) return
  const last = live.value[live.value.length - 1]
  // Sub-pixel jitter adds vertices without changing the stroke; skip it so a
  // slow drag does not produce a huge path.
  if (last && Math.hypot((point.x - last.x) * rect.width, (point.y - last.y) * rect.height) < 1.5) {
    return
  }
  live.value.push(point)
}

function onPointerUp(event: PointerEvent): void {
  if (!drawing) return
  drawing = false
  surface.value?.releasePointerCapture(event.pointerId)
  const points = live.value
  live.value = []
  if (!props.paint || !natural.value || points.length === 0) return
  emit('paint', {
    mode: props.paint.mode,
    points,
    widthNorm: props.paint.widthNorm,
    ratio: natural.value.width / natural.value.height,
  })
}

function onPointerLeave(): void {
  if (!drawing) cursor.value = null
}

/**
 * The circle under the pointer is the real brush size, as a share of the photo.
 *
 * Moved with `transform`, never `left`/`top`, and kept on its own compositor
 * layer (`will-change`). Moving it by `left`/`top` made the browser *repaint*
 * the photo under every position the circle left - including the scrim, whose
 * SVG `<mask>` Chromium and Safari re-rasterise per dirty rectangle, so those
 * rectangles came back undimmed: the "light squares" that trailed the brush. A
 * transformed layer is only re-composited, and nothing underneath is repainted.
 */
const cursorStyle = computed((): Record<string, string> => {
  if (!props.paint || !cursor.value) return {}
  const color =
    props.paint.mode === 'erase'
      ? ERASE_COLOR
      : defectClassStyle(props.paint.defectClass).stroke
  return {
    left: '0',
    top: '0',
    width: `${props.paint.widthNorm * 100}%`,
    aspectRatio: '1',
    transform: `translate3d(${cursor.value.x}px, ${cursor.value.y}px, 0) translate(-50%, -50%)`,
    willChange: 'transform',
    borderColor: color,
  }
})

/**
 * The in-progress stroke, drawn in a box that has the photo's shape. Its width
 * is in the same units as the stroke itself (frame width), so the preview
 * matches the committed mask exactly.
 */
const liveRatio = computed(() => (natural.value ? natural.value.width / natural.value.height : 4 / 3))

const liveViewBox = computed(() => `0 0 1 ${1 / liveRatio.value}`)

/** Y is divided by the ratio because the box is `1 / ratio` tall in frame-width units. */
const livePoints = computed(() =>
  live.value.map((point) => `${point.x},${point.y / liveRatio.value}`).join(' '),
)

const liveColor = computed(() =>
  props.paint?.mode === 'brush' ? defectClassStyle(props.paint.defectClass).stroke : ERASE_COLOR,
)
</script>

<template>
  <div
    ref="host"
    class="relative"
    :class="fit === 'contain' ? 'flex h-full w-full items-center justify-center' : 'w-full'"
  >
    <div
      ref="surface"
      class="relative overflow-hidden bg-slate-950"
      :class="painting ? 'touch-none cursor-none' : ''"
      :style="mediaStyle"
      @pointerdown="onPointerDown"
      @pointermove="onPointerMove"
      @pointerup="onPointerUp"
      @pointercancel="onPointerUp"
      @pointerleave="onPointerLeave"
    >
      <img
        v-if="displaySrc"
        :src="displaySrc"
        :alt="alt"
        loading="lazy"
        decoding="async"
        class="absolute inset-0 h-full w-full object-cover"
        @load="onLoad"
        @error="onImageError"
      />

      <!--
        Its own compositor layer (`will-change: transform`), so the brush cursor
        and the stroke preview moving above it never trigger a partial repaint of
        the masked scrim - see `cursorStyle`.
      -->
      <svg
        v-if="status === 'ready'"
        class="pointer-events-none absolute inset-0 h-full w-full will-change-transform"
        viewBox="0 0 1 1"
        preserveAspectRatio="none"
      >
        <!--
          The scrim is painted once and then *cut open* where the masks are:
          white keeps the scrim, black punches a hole, so a defect shows the
          untouched photo while the rest of the frame recedes.
        -->
        <defs v-if="dim">
          <mask
            :id="maskId"
            maskUnits="userSpaceOnUse"
            x="0"
            y="0"
            width="1"
            height="1"
            style="mask-type: luminance"
          >
            <rect x="0" y="0" width="1" height="1" fill="white" />
            <path
              v-for="(shape, index) in drawable"
              :key="index"
              :d="pathOf(shape.rings)"
              fill="black"
              fill-rule="nonzero"
            />
          </mask>
        </defs>

        <rect
          v-if="dim"
          x="0"
          y="0"
          width="1"
          height="1"
          fill="#020617"
          fill-opacity="0.62"
          :mask="`url(#${maskId})`"
        />

        <g
          v-for="(shape, index) in drawable"
          :key="index"
          :class="[
            shape.active ? 'opacity-100' : 'opacity-60',
            'cursor-pointer hover:opacity-100',
          ]"
        >
          <path
            :d="pathOf(shape.rings)"
            fill-rule="nonzero"
            :fill="defectClassStyle(shape.defectClass).fill"
            :stroke="defectClassStyle(shape.defectClass).stroke"
            :stroke-width="shape.active ? 2.5 : 1.5"
            vector-effect="non-scaling-stroke"
            :class="painting ? 'pointer-events-none' : 'pointer-events-auto'"
            @click.stop="onShapeClick(shape)"
          />
        </g>
      </svg>

      <!--
        The stroke in progress. A single point is a dab, which a polyline cannot
        show, so it is drawn as a circle of the same radius.
      -->
      <svg
        v-if="paint && live.length > 0"
        class="pointer-events-none absolute inset-0 h-full w-full will-change-transform"
        :viewBox="liveViewBox"
        preserveAspectRatio="none"
        :stroke="liveColor"
        :fill="liveColor"
        stroke-opacity="0.6"
        fill-opacity="0.6"
      >
        <circle
          v-if="live.length === 1"
          :cx="live[0]!.x"
          :cy="live[0]!.y / liveRatio"
          :r="paint.widthNorm / 2"
          stroke="none"
        />
        <polyline
          v-else
          :points="livePoints"
          fill="none"
          :stroke-width="paint.widthNorm"
          stroke-linecap="round"
          stroke-linejoin="round"
        />
      </svg>

      <div
        v-if="painting && cursor"
        class="pointer-events-none absolute rounded-full border-2 shadow-[0_0_0_1px_rgba(0,0,0,0.55)]"
        :style="cursorStyle"
      />

      <div
        v-if="status === 'loading' && displaySrc"
        class="absolute inset-0 flex items-center justify-center bg-slate-900/90 text-slate-400"
      >
        <AppSpinner :label="t('inspector.workspace.canvas.loading')" />
      </div>

      <div
        v-else-if="status === 'failed'"
        class="absolute inset-0 flex items-center justify-center px-4 text-center text-xs text-rose-300"
      >
        {{ t('inspector.workspace.canvas.failed') }}
      </div>

      <div
        v-else-if="!src"
        class="absolute inset-0 flex items-center justify-center px-4 text-center text-xs text-slate-500"
      >
        {{ emptyCaption }}
      </div>
    </div>
  </div>
</template>
