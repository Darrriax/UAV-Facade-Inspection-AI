<script setup lang="ts">
/**
 * A defect's frame on the whole screen, for looking at it closely.
 *
 * The card in the 3D page is deliberately small - it is a pointer to a place on
 * the wall, not a reading surface - so clicking it escalates to this: the same
 * photo and the same mask, as large as the window allows, with the same
 * masks/plain-photo switch the 2D reviewer has.
 *
 * Escape closes it, as does the button; both lead to the same `close` event, so
 * the caller owns whether anything is selected at all.
 *
 * `zoomable` (the 2D workspace's full-screen original) adds zoom and pan: the
 * wheel or +/- zooms towards the pointer, a drag pans, a double click and 0
 * return to "fit". It is a CSS transform on the photo's wrapper, so the overlay
 * keeps measuring the untransformed box and the masks stay on their defects at
 * every zoom level.
 */

import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'

import AppIcon from '@/components/AppIcon.vue'
import DefectMaskOverlay from '@/components/workspace/DefectMaskOverlay.vue'
import type { MaskShape } from '@/utils/defects'

const props = defineProps<{
  /** Signed URL of the frame; null renders the overlay's own empty state. */
  src: string | null
  /** Masks to draw on top, in normalized [0, 1] coordinates. */
  shapes: MaskShape[]
  /** The defect class, shown as the title. */
  title: string
  /** The frame's filename, shown under the title. */
  subtitle?: string
  /** Masks or plain photo to open in; masks when omitted. */
  initialView?: 'photo' | 'defects'
  /** Enables zoom and pan. */
  zoomable?: boolean
}>()

const emit = defineEmits<{
  close: []
}>()

const { t } = useI18n()

//: What the big photo shows, with the same two modes the 2D reviewer has:
//: the damage masks over a dimmed frame, or the untouched frame itself.
type ViewMode = 'photo' | 'defects'
const NEXT_VIEW: Record<ViewMode, ViewMode> = { photo: 'defects', defects: 'photo' }
const viewMode = ref<ViewMode>(props.initialView ?? 'defects')

// ---------------------------------------------------------------- zoom/pan
const MIN_SCALE = 1
const MAX_SCALE = 8
const scale = ref(1)
const offset = ref({ x: 0, y: 0 })
const stage = ref<HTMLElement | null>(null)
let drag: { x: number; y: number; startX: number; startY: number } | null = null

const transformStyle = computed(() => ({
  transform: `translate(${offset.value.x}px, ${offset.value.y}px) scale(${scale.value})`,
  transformOrigin: '0 0',
}))

/** Zoom to `next`, keeping the stage point (`px`, `py`) where it is on screen. */
function zoomTo(next: number, px?: number, py?: number): void {
  const element = stage.value
  const clamped = Math.min(MAX_SCALE, Math.max(MIN_SCALE, next))
  if (!element) return
  const x = px ?? element.clientWidth / 2
  const y = py ?? element.clientHeight / 2
  const ratio = clamped / scale.value
  offset.value = clamped === 1
    ? { x: 0, y: 0 }
    : { x: x - (x - offset.value.x) * ratio, y: y - (y - offset.value.y) * ratio }
  scale.value = clamped
}

function onWheel(event: WheelEvent): void {
  if (!props.zoomable || !stage.value) return
  event.preventDefault()
  const rect = stage.value.getBoundingClientRect()
  zoomTo(scale.value * (event.deltaY < 0 ? 1.2 : 1 / 1.2), event.clientX - rect.left, event.clientY - rect.top)
}

function onPointerDown(event: PointerEvent): void {
  if (!props.zoomable || scale.value === 1 || event.button !== 0) return
  drag = { x: offset.value.x, y: offset.value.y, startX: event.clientX, startY: event.clientY }
  stage.value?.setPointerCapture(event.pointerId)
}

function onPointerMove(event: PointerEvent): void {
  if (!drag) return
  offset.value = { x: drag.x + event.clientX - drag.startX, y: drag.y + event.clientY - drag.startY }
}

function onPointerUp(event: PointerEvent): void {
  if (!drag) return
  drag = null
  stage.value?.releasePointerCapture(event.pointerId)
}

function onDoubleClick(event: MouseEvent): void {
  if (!props.zoomable || !stage.value) return
  const rect = stage.value.getBoundingClientRect()
  zoomTo(scale.value > 1 ? 1 : 2.5, event.clientX - rect.left, event.clientY - rect.top)
}

/** The view the eye button switches to; the icon shows the one on screen now. */
const viewLabel = computed(() =>
  t('inspector.workspace.view.next', { mode: t(`inspector.workspace.view.${NEXT_VIEW[viewMode.value]}`) }),
)

function onKey(event: KeyboardEvent): void {
  if (event.key === 'Escape') emit('close')
  if (!props.zoomable) return
  if (event.key === '+' || event.key === '=') zoomTo(scale.value * 1.25)
  else if (event.key === '-') zoomTo(scale.value / 1.25)
  else if (event.key === '0') zoomTo(1)
}

onMounted(() => window.addEventListener('keydown', onKey))
onBeforeUnmount(() => window.removeEventListener('keydown', onKey))
</script>

<template>
  <div
    class="fixed inset-0 z-50 flex flex-col bg-slate-950/95 backdrop-blur-sm"
    role="dialog"
    aria-modal="true"
    :aria-label="title"
  >
    <header class="flex items-center gap-3 px-4 py-3 text-slate-100">
      <div class="min-w-0 flex-1">
        <p class="truncate text-sm font-semibold">{{ title }}</p>
        <p v-if="subtitle" class="truncate text-xs text-slate-400">{{ subtitle }}</p>
      </div>

      <!--
        Toggles masks <-> plain photo, exactly as the 2D reviewer does: the
        icon shows the view on screen, the label names the view a press
        switches to.
      -->
      <button
        type="button"
        class="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-full border transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-400"
        :class="
          viewMode === 'photo'
            ? 'border-white/15 bg-slate-900 text-slate-300 hover:bg-slate-800'
            : 'border-blue-400 bg-blue-500/20 text-blue-100 hover:bg-blue-500/30'
        "
        :data-view="viewMode"
        :aria-label="viewLabel"
        :title="viewLabel"
        @click="viewMode = NEXT_VIEW[viewMode]"
      >
        <AppIcon :name="viewMode === 'photo' ? 'eyeOff' : 'eye'" class="h-4 w-4" />
      </button>

      <template v-if="zoomable">
        <button
          type="button"
          class="shrink-0 rounded-lg border border-white/15 p-1.5 text-slate-200 transition hover:bg-white/10 disabled:opacity-40"
          :disabled="scale <= MIN_SCALE"
          :aria-label="t('inspector.model3d.photo.zoomOut')"
          :title="t('inspector.model3d.photo.zoomOut')"
          @click="zoomTo(scale / 1.25)"
        >
          <AppIcon name="zoomOut" class="h-4 w-4" />
        </button>
        <button
          type="button"
          class="min-w-12 shrink-0 rounded-lg border border-white/15 px-2 py-1 text-xs tabular-nums text-slate-200 transition hover:bg-white/10"
          :title="t('inspector.model3d.photo.zoomReset')"
          @click="zoomTo(1)"
        >
          {{ Math.round(scale * 100) }}%
        </button>
        <button
          type="button"
          class="shrink-0 rounded-lg border border-white/15 p-1.5 text-slate-200 transition hover:bg-white/10 disabled:opacity-40"
          :disabled="scale >= MAX_SCALE"
          :aria-label="t('inspector.model3d.photo.zoomIn')"
          :title="t('inspector.model3d.photo.zoomIn')"
          @click="zoomTo(scale * 1.25)"
        >
          <AppIcon name="zoomIn" class="h-4 w-4" />
        </button>
      </template>

      <button
        type="button"
        class="shrink-0 rounded-lg border border-white/15 p-1.5 text-slate-200 transition hover:bg-white/10"
        :aria-label="t('inspector.model3d.photo.close')"
        @click="emit('close')"
      >
        <AppIcon name="close" class="h-4 w-4" />
      </button>
    </header>

    <div
      ref="stage"
      class="relative min-h-0 flex-1 overflow-hidden"
      :class="zoomable && scale > 1 ? 'cursor-grab active:cursor-grabbing' : ''"
      @wheel="onWheel"
      @pointerdown="onPointerDown"
      @pointermove="onPointerMove"
      @pointerup="onPointerUp"
      @pointercancel="onPointerUp"
      @dblclick="onDoubleClick"
    >
      <div class="h-full w-full" :style="transformStyle">
        <DefectMaskOverlay
          :src="src"
          :shapes="viewMode === 'defects' ? shapes : []"
          fit="contain"
          :dim="viewMode === 'defects'"
          :alt="subtitle ?? title"
          :empty-label="t('inspector.model3d.photo.failed')"
        />
      </div>
    </div>
  </div>
</template>
