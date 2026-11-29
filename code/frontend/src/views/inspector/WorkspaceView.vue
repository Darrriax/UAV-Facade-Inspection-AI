<script setup lang="ts">
/**
 * The project's defect review workspace: the photo in the middle, the findings
 * the model reported in the panel beside it.
 *
 * **The frame is the unit of review, and every frame is here.** The carousel
 * walks the whole sortie in natural filename order, so a photo the model found
 * nothing on is reachable and reads as "clean" rather than as a missing row.
 * Per-frame counts from the server (`object_count`, `unverified_count`) let the
 * carousel be filtered to the frames with damage, or with damage still to
 * review, across hundreds of frames without loading every detection. The
 * filter is strict: the strip, the counter and the arrows only ever show
 * frames of the chosen category (see `keepFrameInCategory`).
 *
 * **The panel and the canvas talk about objects, not detections.** A model run
 * at a low confidence threshold reports one crack several times;
 * `mergeDetections` folds the detections that share an `object_index` into one
 * object, and both halves of the screen render that: one outline on the photo,
 * one row in the list. Every action - confirm, delete, re-classify, comment,
 * brush, eraser - applies to all of an object's detections.
 *
 * **One user action is one request, and can be undone.** Each action is sent as
 * a single `POST /defects/batch` (one transaction, one 3D re-mapping), and is
 * recorded with its exact inverse, so Ctrl+Z / Ctrl+X (or Ctrl+Y, Ctrl+Shift+Z)
 * replay it either way. Undoing a delete re-creates the rows with their original
 * geometry, class, confidence, review state and note; the server gives them new
 * ids, which `aliases` maps the history's ids onto.
 *
 * **View state lives in the URL where it is shareable.** `?frame=<image id>` and
 * `?defect=<defect id>` are query parameters, so the back button works and an
 * inspector can link a colleague to one specific crack. The class, the armed
 * tool, the filter and the masks switch are local UI state.
 *
 * **A 3D project gets a switch, not a second panel.** The reconstruction viewer
 * is a page of its own, reached from the header switch.
 */

import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'
import type { LocationQueryRaw } from 'vue-router'

import { describeApiError } from '@/api/client'
import {
  applyDefectBatch,
  getProject,
  listAllFrameDefects,
  listAllProjectFrames,
} from '@/api/projects'
import AppIcon from '@/components/AppIcon.vue'
import AppSpinner from '@/components/AppSpinner.vue'
import ProjectViewHeader from '@/components/ProjectViewHeader.vue'
import FrameReviewer from '@/components/workspace/FrameReviewer.vue'
import PhotoLightbox from '@/components/workspace/PhotoLightbox.vue'
import { useToasts } from '@/composables/useToasts'
import { useAuthStore } from '@/stores/auth'
import { DEFECT_CLASSES } from '@/types/api'
import type {
  Defect,
  DefectBatchOperation,
  DefectBatchResponse,
  DefectClass,
  DefectRestorePayload,
  DefectUpdateFields,
  MaskRing,
  Project,
  ProjectStats,
  ReviewFrame,
} from '@/types/api'
import {
  defectClassStyle,
  formatConfidence,
  groupByFrame,
  isObjectFocused,
  mergeDetections,
  objectComment,
  objectConfidence,
  objectVerified,
  type CanvasTool,
  type FrameFilter,
  type FrameGroup,
  type MaskObject,
  type ViewMode,
} from '@/utils/defects'
import { containsPoint, paintStroke, type PaintSettings, type PaintStroke } from '@/utils/maskPaint'

/** The two classes the model can produce, in the order the panel lists them. */
const CLASS_ORDER: readonly DefectClass[] = [DEFECT_CLASSES.CRACK, DEFECT_CLASSES.SPALLING]

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const toasts = useToasts()
const { t } = useI18n()

const projectId = computed(() => String(route.params.projectId ?? ''))

const project = ref<Project | null>(null)
const defects = ref<Defect[]>([])
const reviewFrames = ref<ReviewFrame[]>([])
/** Project-wide counters; `defects` holds only the active frame's rows. */
const stats = ref<ProjectStats | null>(null)
/** The frame whose detections are in `defects`; avoids duplicate fetches. */
const loadedFrameId = ref<string | null>(null)
const loading = ref(true)
const error = ref<string | null>(null)
/** Monotonic token so a slow frame response cannot overwrite a newer one. */
let frameLoadSequence = 0
/** Defect ids whose request is in flight. */
const busy = ref<string[]>([])

/** Armed tool: the brush or the eraser, or `null` when the photo is only viewed. */
const tool = ref<CanvasTool>(null)
/** The class new brush strokes are drawn in. */
const activeClass = ref<DefectClass>(DEFECT_CLASSES.CRACK)
/**
 * What the canvas shows. Masks first: they are what this screen is for, and a
 * reviewer who opened it to a bare photo had to find the eye button before
 * seeing a single finding. `M` toggles.
 */
const viewMode = ref<ViewMode>('defects')
/** Which frames the carousel and the arrows walk through. */
const frameFilter = ref<FrameFilter>('all')
/** The full-resolution original, full screen (`F`). */
const lightboxOpen = ref(false)
/** The object whose class switch is open in the list, if any. */
const classEditFor = ref<string | null>(null)

/** The note about the selected object, as it sits in the editor. */
const commentDraft = ref('')
const commentSaving = ref(false)
/** Mirrors the API's cap, so the counter and the server agree. */
const COMMENT_MAX = 2000

/** Natural order: `DJI_0002` before `DJI_0010`, the order the drone shot them. */
const fileOrder = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' })

// --------------------------------------------------------------- frame counts
/**
 * `objects` / `unverified` per frame: from the server for every frame, then
 * recomputed locally for the frame on screen after each edit (its rows are the
 * only ones loaded, and they are the ones that just changed).
 */
const frameCounts = ref<Record<string, { objects: number; unverified: number }>>({})

/**
 * Counts of a frame that is not on screen, after an undo/redo changed it. Its
 * rows are not loaded, so they are fetched once - the same request opening the
 * frame would make.
 */
async function recountRemoteFrame(imageId: string): Promise<void> {
  try {
    const rows = await listAllFrameDefects(projectId.value, imageId)
    const objects = mergeDetections(rows)
    frameCounts.value = {
      ...frameCounts.value,
      [imageId]: {
        objects: objects.length,
        unverified: objects.filter((object) => !objectVerified(object)).length,
      },
    }
  } catch {
    // The strip catches up when the frame is opened.
  }
}

function recountFrame(imageId: string): void {
  const objects = mergeDetections(defects.value.filter((item) => item.image_id === imageId))
  frameCounts.value = {
    ...frameCounts.value,
    [imageId]: {
      objects: objects.length,
      unverified: objects.filter((object) => !objectVerified(object)).length,
    },
  }
}

// ------------------------------------------------------------------ derived
const frames = computed<FrameGroup[]>(() =>
  groupByFrame(reviewFrames.value, defects.value).map((frame) => ({
    ...frame,
    objectCount: frameCounts.value[frame.imageId]?.objects ?? 0,
    unverifiedCount: frameCounts.value[frame.imageId]?.unverified ?? 0,
  })),
)

/**
 * Project-wide counters for a 2D project's header. Re-read from the server
 * after every action (`refreshProjectStats`), so they never drift from what the
 * statistics everywhere else say.
 */
const counts = computed(() => ({
  frames: reviewFrames.value.length || stats.value?.total_images || 0,
  total: stats.value?.total_defects ?? 0,
  verified: stats.value?.verified_defects ?? 0,
}))

const classCounts = computed<Record<DefectClass, number>>(() => ({
  [DEFECT_CLASSES.CRACK]: stats.value?.crack_defects ?? 0,
  [DEFECT_CLASSES.SPALLING]: stats.value?.spalling_defects ?? 0,
}))

const selectedDefectId = computed<string | null>(() => {
  const value = route.query.defect
  return typeof value === 'string' ? value : null
})

const selectedDefect = computed<Defect | null>(
  () => defects.value.find((defect) => defect.id === selectedDefectId.value) ?? null,
)

/**
 * The frame on screen: the selected defect's, else the linked one, else the
 * first. A `?frame=` that points at a frame this project no longer has (or never
 * had) is ignored rather than rendered as an empty canvas.
 */
const activeImageId = computed<string | null>(() => {
  if (selectedDefect.value) return selectedDefect.value.image_id
  const linked = route.query.frame
  if (typeof linked === 'string' && frames.value.some((frame) => frame.imageId === linked)) {
    return linked
  }
  return frames.value[0]?.imageId ?? null
})

function inCategory(frame: FrameGroup, filter: FrameFilter): boolean {
  if (filter === 'defects') return frame.objectCount > 0
  if (filter === 'unverified') return frame.unverifiedCount > 0
  return true
}

/** The frames of the chosen category - strictly, the frame on screen included. */
const visibleFrames = computed<FrameGroup[]>(() =>
  frames.value.filter((frame) => inCategory(frame, frameFilter.value)),
)

const visibleIndex = computed(() => {
  const found = visibleFrames.value.findIndex((frame) => frame.imageId === activeImageId.value)
  return found === -1 ? 0 : found
})

/** The category has no frames at all: the canvas shows an empty state instead. */
const categoryEmpty = computed(() => visibleFrames.value.length === 0)

/**
 * The frame on screen, or null while the chosen category is empty - the panel
 * then lists nothing rather than the objects of a frame that is not in view.
 */
const activeFrame = computed<FrameGroup | null>(() => {
  if (categoryEmpty.value) return null
  return frames.value.find((frame) => frame.imageId === activeImageId.value) ?? null
})

/**
 * Keep the frame on screen inside the chosen category.
 *
 * Choosing a category opens its first frame. When the frame on screen *leaves*
 * the category - its last unconfirmed object was just confirmed, or its last
 * object deleted - the next frame of the category (in sortie order, wrapping
 * round) opens instead, which is the natural "review queue" flow. Undo is not
 * affected: every action is recorded with the frame it was made on, so undoing
 * it puts the object back, the frame re-enters the category, and undo opens it
 * again. A frame that an undo or redo leaves outside the category is passed
 * over the same way.
 */
function keepFrameInCategory(): void {
  if (frameFilter.value === 'all' || categoryEmpty.value) return
  const current = activeImageId.value
  if (current && visibleFrames.value.some((frame) => frame.imageId === current)) return
  const all = frames.value
  // The frame that just left the category is still in the URL: continue after it.
  const anchor = all.findIndex((frame) => frame.imageId === current)
  const next =
    anchor === -1
      ? visibleFrames.value[0]
      : [...all.slice(anchor + 1), ...all.slice(0, anchor + 1)].find((frame) =>
          inCategory(frame, frameFilter.value),
        )
  if (next) selectFrame(next.imageId)
}

watch(frameFilter, () => {
  // A new category starts at its first frame.
  const first = visibleFrames.value[0]
  if (first && first.imageId !== activeImageId.value) selectFrame(first.imageId)
})

watch(
  () => visibleFrames.value.map((frame) => frame.imageId).join(','),
  () => keepFrameInCategory(),
)

/** The visible frame's damage, merged into the objects an inspector reasons about. */
const maskObjects = computed<MaskObject[]>(() =>
  mergeDetections(activeFrame.value?.defects ?? []),
)

/** The object a comment would be written to, or null when nothing is focused. */
const selectedObject = computed<MaskObject | null>(
  () => maskObjects.value.find((object) => isObjectFocused(object, selectedDefectId.value)) ?? null,
)

/**
 * Photos the selected object's physical defect is on (its 3D group), when more
 * than one: the note is then shared with the 3D page and the report.
 */
const sharedPhotoCount = computed(() => {
  const counts = (selectedObject.value?.members ?? []).map((member) => member.group_photo_count ?? 0)
  const count = counts.length ? Math.max(...counts) : 0
  return count > 1 ? count : null
})

/** The stored note of the selected object, trimmed for comparison. */
const savedComment = computed(() => (selectedObject.value ? objectComment(selectedObject.value) : ''))
const commentDirty = computed(() => commentDraft.value.trim() !== savedComment.value.trim())

const canEdit = computed(() => auth.isInspector)

/** Mac keyboards say ⌘ where PCs say Ctrl; the shortcuts accept both either way. */
const isMac = /mac|iphone|ipad/i.test(
  (navigator as Navigator & { userAgentData?: { platform?: string } }).userAgentData?.platform ??
    navigator.platform ??
    '',
)
const MOD = isMac ? '⌘' : 'Ctrl'

/** The keyboard help: one row per shortcut, keys as they are printed on the key caps. */
const shortcutRows = computed(() => [
  { keys: ['←', '→'], label: t('inspector.workspace.keys.frames') },
  { keys: ['Enter'], label: t('inspector.workspace.keys.confirm') },
  { keys: ['M'], label: t('inspector.workspace.keys.masks') },
  { keys: ['F'], label: t('inspector.workspace.keys.fullscreen') },
  { keys: ['Esc'], label: t('inspector.workspace.keys.close') },
  { keys: [`${MOD}+Z`], label: t('inspector.workspace.keys.undo') },
  { keys: [`${MOD}+X`, `${MOD}+Y`], label: t('inspector.workspace.keys.redo') },
])

const keysOpen = ref(false)
const keysPanel = ref<HTMLElement | null>(null)
const keysButton = ref<HTMLElement | null>(null)
/**
 * Where the popup sits: fixed to the viewport just above the "i" button. The
 * side panel clips its own overflow (it scrolls), so a popup positioned inside
 * it was cut off on a phone, where the panel is only a third of the screen.
 */
const keysStyle = ref<Record<string, string>>({})

function toggleKeys(): void {
  keysOpen.value = !keysOpen.value
  const rect = keysButton.value?.getBoundingClientRect()
  if (!keysOpen.value || !rect) return
  keysStyle.value = {
    left: `${Math.max(8, rect.left)}px`,
    bottom: `${window.innerHeight - rect.top + 8}px`,
    maxHeight: `${Math.max(160, rect.top - 16)}px`,
  }
}

/** Closes the keyboard help on a click anywhere outside it (and its button). */
function onDocumentPointer(event: PointerEvent): void {
  if (!keysOpen.value) return
  const target = event.target as Node | null
  if (keysPanel.value?.contains(target) || keysButton.value?.contains(target)) return
  keysOpen.value = false
}

/** Lightbox masks: the same objects, drawn over the original. */
const lightboxShapes = computed(() =>
  maskObjects.value.map((object) => ({
    id: object.id,
    rings: object.rings,
    defectClass: object.defectClass,
    active: isObjectFocused(object, selectedDefectId.value),
  })),
)

const TOOLS: readonly {
  id: Exclude<CanvasTool, null>
  labelKey: string
  icon: 'brush' | 'eraser'
}[] = [
  { id: 'brush', labelKey: 'inspector.workspace.tools.brush', icon: 'brush' },
  { id: 'erase', labelKey: 'inspector.workspace.tools.eraser', icon: 'eraser' },
]

// ------------------------------------------------------------------- loading
onMounted(load)

/** The frame the URL asks for, or the first frame. */
function preferredFrameId(candidateFrames: readonly ReviewFrame[]): string | null {
  const linked = route.query.frame
  if (typeof linked === 'string' && candidateFrames.some((frame) => frame.id === linked)) {
    return linked
  }
  return candidateFrames[0]?.id ?? null
}

/**
 * Fetch the detections for one frame.
 *
 * The project rollup provides totals; loading all 11k rows just to draw one
 * frame is what made a 395-photo project take tens of seconds to open.
 */
async function loadFrameDefects(
  imageId: string,
  { throwOnError = false }: { throwOnError?: boolean } = {},
): Promise<void> {
  const sequence = ++frameLoadSequence
  loadedFrameId.value = imageId
  defects.value = []
  try {
    const loaded = await listAllFrameDefects(projectId.value, imageId)
    if (sequence === frameLoadSequence && activeImageId.value === imageId) {
      defects.value = loaded
      recountFrame(imageId)
    }
  } catch (cause) {
    if (sequence !== frameLoadSequence) return
    loadedFrameId.value = null
    if (throwOnError) throw cause
    toasts.error(t('inspector.workspace.loadError'), describeApiError(cause))
  }
}

async function load(): Promise<void> {
  loading.value = true
  error.value = null
  const id = projectId.value
  if (!id) {
    error.value = t('inspector.workspace.missingId')
    loading.value = false
    return
  }

  try {
    const [loadedProject, loadedFrames] = await Promise.all([
      getProject(id),
      listAllProjectFrames(id),
    ])
    project.value = loadedProject
    stats.value = loadedProject.stats
    const sorted = [...loadedFrames].sort((left, right) =>
      fileOrder.compare(left.file_path, right.file_path),
    )
    frameCounts.value = Object.fromEntries(
      sorted.map((frame) => [
        frame.id,
        { objects: frame.object_count, unverified: frame.unverified_count },
      ]),
    )
    const initialFrameId = preferredFrameId(sorted)
    loadedFrameId.value = initialFrameId
    reviewFrames.value = sorted
    if (initialFrameId) {
      await loadFrameDefects(initialFrameId, { throwOnError: true })
    }
  } catch (cause) {
    error.value = describeApiError(cause)
  } finally {
    loading.value = false
  }
}

let statsRefreshTimer: number | null = null

/**
 * Re-read the project's counters after an action, in the background.
 *
 * The header of a 3D project prints the project's own rollup, which used to be
 * read once on load and so never moved after a confirm or a delete. The 3D
 * defect count additionally changes only once the worker has re-mapped the
 * masks (a few seconds after the action), hence the second, delayed read.
 */
function refreshProjectStats(): void {
  const id = projectId.value
  const read = async (): Promise<void> => {
    try {
      const loaded = await getProject(id)
      if (projectId.value !== id) return
      project.value = loaded
      stats.value = loaded.stats
    } catch {
      // Best-effort: the counters catch up on the next action or reload.
    }
  }
  void read()
  if (project.value?.needs_3d_model) {
    if (statsRefreshTimer !== null) window.clearTimeout(statsRefreshTimer)
    statsRefreshTimer = window.setTimeout(() => void read(), 12_000)
  }
}

watch(activeImageId, (imageId) => {
  if (imageId && imageId !== loadedFrameId.value) {
    void loadFrameDefects(imageId)
  }
})

/**
 * Fill the editor from whichever object is selected. Follows the selection
 * rather than the frame: an unsaved draft is replaced, because the box belongs
 * to the object it describes.
 */
watch(
  () => selectedObject.value?.id ?? null,
  () => {
    commentDraft.value = savedComment.value
  },
  { immediate: true },
)

// -------------------------------------------------------------- navigation
function updateQuery(patch: Record<string, string | undefined>): void {
  const query: LocationQueryRaw = { ...route.query }
  for (const [key, value] of Object.entries(patch)) {
    if (value === undefined) delete query[key]
    else query[key] = value
  }
  void router.replace({ query })
}

function selectFrame(imageId: string): void {
  // Changing frame clears the defect focus: that mask is not on screen anymore.
  updateQuery({ frame: imageId, defect: undefined })
}

/** One step through the carousel as it is filtered. */
function stepFrame(offset: number): void {
  const next = visibleFrames.value[visibleIndex.value + offset]
  if (next) selectFrame(next.imageId)
}

/** Loads an object's frame *and* highlights it - used by both panels. */
function focusObject(object: MaskObject): void {
  const first = object.members[0]
  if (!first) return
  activeClass.value = object.defectClass
  updateQuery({ frame: first.image_id, defect: object.id })
}

function setClass(next: DefectClass): void {
  activeClass.value = next
}

function setTool(next: Exclude<CanvasTool, null>): void {
  if (!canEdit.value) return
  // A second click on the armed tool disarms it.
  tool.value = tool.value === next ? null : next
  // Painting over a hidden mask is blind, so arming a tool shows the masks.
  if (tool.value) viewMode.value = 'defects'
}

function setView(next: ViewMode): void {
  viewMode.value = next
}

function objectBusy(object: MaskObject): boolean {
  return object.members.some((member) => busy.value.includes(member.id))
}

function objectActionLabel(object: MaskObject, action: 'confirm' | 'clear' | 'delete'): string {
  const label = t(defectClassStyle(object.defectClass).labelKey).toLowerCase()
  const confidence = formatConfidence(objectConfidence(object))
  return t(`inspector.workspace.objects.action.${action}`, { label, confidence })
}

/** "The model predicted: crack", when the class was changed by a reviewer. */
function predictedNote(object: MaskObject): string | undefined {
  const predicted = object.members[0]?.predicted_class
  if (!predicted || predicted === object.defectClass) return undefined
  return t('inspector.workspace.classSwitch.predicted', {
    label: t(defectClassStyle(predicted).labelKey).toLowerCase(),
  })
}

// ----------------------------------------------------------- undo and redo
/**
 * An operation as the history stores it. `restore` and `create` carry a `ref`:
 * the id the re-created row stands for, so later operations naming that id can
 * be pointed at the row the server actually created (`aliases`).
 */
type LocalOp =
  | { op: 'update'; id: string; fields: DefectUpdateFields }
  | { op: 'delete'; id: string }
  | { op: 'restore'; ref: string; row: DefectRestorePayload }
  | { op: 'create'; ref: string; image_id: string; defect_class: DefectClass; mask_polygon: MaskRing[] }

interface HistoryEntry {
  /** The frame the action was made on, shown again when it is undone or redone. */
  imageId: string
  undo: LocalOp[]
  redo: LocalOp[]
}

const HISTORY_LIMIT = 100
const undoStack = ref<HistoryEntry[]>([])
const redoStack = ref<HistoryEntry[]>([])
/** Id in the history -> id of the row that now stands for it. */
const aliases = new Map<string, string>()

function resolve(id: string): string {
  let current = id
  for (let hops = 0; hops < 1000 && aliases.has(current); hops += 1) {
    current = aliases.get(current) ?? current
  }
  return current
}

/** Everything needed to bring a deleted row back exactly as it was. */
function snapshot(defect: Defect): DefectRestorePayload {
  return {
    image_id: defect.image_id,
    defect_class: defect.defect_class,
    predicted_class: defect.predicted_class,
    confidence_score: defect.confidence_score,
    mask_polygon: defect.mask_polygon ?? [],
    is_verified: defect.is_verified,
    object_index: defect.object_index,
    comment: defect.comment ?? null,
  }
}

/**
 * Writes run one after another, edits and undo/redo alike: each reads the rows
 * as they are when it runs, so two quick strokes - or a stroke and an undo -
 * cannot both start from the same old state.
 */
let writeQueue: Promise<unknown> = Promise.resolve()

function enqueue<T>(work: () => Promise<T>): Promise<T> {
  const next = writeQueue.then(work, work)
  writeQueue = next.catch(() => undefined)
  return next
}

/** Send one action's operations as a single batch and fold the answer in. */
async function execute(ops: LocalOp[]): Promise<DefectBatchResponse> {
  const operations: DefectBatchOperation[] = ops.map((op) => {
    if (op.op === 'update') return { op: 'update', id: resolve(op.id), ...op.fields }
    if (op.op === 'delete') return { op: 'delete', id: resolve(op.id) }
    if (op.op === 'restore') return { op: 'restore', ...op.row }
    return {
      op: 'create',
      image_id: op.image_id,
      defect_class: op.defect_class,
      mask_polygon: op.mask_polygon,
    }
  })
  const ids = operations.flatMap((operation) => ('id' in operation ? [operation.id] : []))
  busy.value = [...busy.value, ...ids]
  try {
    const response = await applyDefectBatch(projectId.value, operations)
    // Rows come back in operation order (deletes excluded): pair re-created
    // rows with the ids they stand for.
    let position = 0
    for (const op of ops) {
      if (op.op === 'delete') continue
      const row = response.defects[position]
      position += 1
      if (row && (op.op === 'restore' || op.op === 'create')) aliases.set(op.ref, row.id)
    }
    applyResponse(response)
    return response
  } finally {
    busy.value = busy.value.filter((id) => !ids.includes(id))
  }
}

function applyResponse(response: DefectBatchResponse): void {
  const deleted = new Set(response.deleted)
  const onScreen = loadedFrameId.value
  const byId = new Map(
    response.defects.filter((row) => row.image_id === onScreen).map((row) => [row.id, row]),
  )
  const kept = defects.value
    .filter((row) => !deleted.has(row.id))
    .map((row) => {
      const updated = byId.get(row.id)
      if (updated) byId.delete(row.id)
      return updated ?? row
    })
  defects.value = [...kept, ...byId.values()]
  // A deleted object must not stay focused in the URL.
  if (selectedDefectId.value !== null && deleted.has(selectedDefectId.value)) {
    updateQuery({ defect: undefined })
  }
  if (onScreen) recountFrame(onScreen)
  refreshProjectStats()
}

/** Run a new action, and record it for undo. */
async function perform(entry: HistoryEntry, failureKey: string): Promise<DefectBatchResponse | null> {
  return enqueue(async () => {
    try {
      const response = await execute(entry.redo)
      undoStack.value = [...undoStack.value.slice(-(HISTORY_LIMIT - 1)), entry]
      redoStack.value = []
      return response
    } catch (cause) {
      toasts.error(t(failureKey), describeApiError(cause))
      await refreshDefects()
      return null
    }
  })
}

const canUndo = computed(() => canEdit.value && undoStack.value.length > 0)
const canRedo = computed(() => canEdit.value && redoStack.value.length > 0)

/** Replay an action backwards or forwards, then show the frame it was made on. */
function travel(direction: 'undo' | 'redo'): void {
  const from = direction === 'undo' ? undoStack : redoStack
  const to = direction === 'undo' ? redoStack : undoStack
  const entry = from.value[from.value.length - 1]
  if (!entry || !canEdit.value) return
  from.value = from.value.slice(0, -1)
  void enqueue(async () => {
    try {
      await execute(direction === 'undo' ? entry.undo : entry.redo)
      to.value = [...to.value, entry]
      // The action was made on another frame: its counts decide whether it
      // belongs to the chosen category now, so read them before choosing.
      if (entry.imageId !== loadedFrameId.value) await recountRemoteFrame(entry.imageId)
      // Show the frame the action was made on - unless it is outside the chosen
      // category now, in which case the category's next frame stays on screen.
      const frame = frames.value.find((item) => item.imageId === entry.imageId)
      if (entry.imageId !== activeImageId.value && frame && inCategory(frame, frameFilter.value)) {
        selectFrame(entry.imageId)
      }
    } catch (cause) {
      // The action could not be replayed (somebody else changed the rows):
      // it is dropped rather than retried forever.
      toasts.error(t('inspector.workspace.toast.updateFailed'), describeApiError(cause))
      await refreshDefects()
    }
  })
}

function undo(): void {
  travel('undo')
}

function redo(): void {
  travel('redo')
}

/** Reload the active frame and the project rollup after a failure. */
async function refreshDefects(): Promise<void> {
  const imageId = activeImageId.value
  if (!imageId) return
  try {
    const [loadedDefects, loadedProject] = await Promise.all([
      listAllFrameDefects(projectId.value, imageId),
      getProject(projectId.value),
    ])
    if (activeImageId.value === imageId) {
      defects.value = loadedDefects
      project.value = loadedProject
      stats.value = loadedProject.stats
      loadedFrameId.value = imageId
      recountFrame(imageId)
    }
  } catch {
    // Intentionally best-effort; the caller's toast already explained the problem.
  }
}

// ----------------------------------------------------------------- actions
function imageOf(object: MaskObject): string {
  return object.members[0]?.image_id ?? activeImageId.value ?? ''
}

/** Remove an object: every detection it was merged from, restorable by undo. */
function removeObject(object: MaskObject): void {
  if (!canEdit.value || objectBusy(object)) return
  void perform(
    {
      imageId: imageOf(object),
      redo: object.members.map((member) => ({ op: 'delete', id: member.id })),
      undo: object.members.map((member) => ({
        op: 'restore',
        ref: member.id,
        row: snapshot(member),
      })),
    },
    'inspector.workspace.toast.deleteFailed',
  )
}

/** Confirm or clear a whole object: the detections it was merged from. */
function toggleObjectVerified(object: MaskObject, isVerified: boolean): void {
  const pending = object.members.filter((member) => member.is_verified !== isVerified)
  if (!canEdit.value || pending.length === 0 || objectBusy(object)) return
  void perform(
    {
      imageId: imageOf(object),
      redo: pending.map((member) => ({ op: 'update', id: member.id, fields: { is_verified: isVerified } })),
      undo: pending.map((member) => ({
        op: 'update',
        id: member.id,
        fields: { is_verified: member.is_verified },
      })),
    },
    'inspector.workspace.toast.updateFailed',
  )
}

/** Re-classify an object (crack <-> spalling); the model's answer is kept server-side. */
function setObjectClass(object: MaskObject, next: DefectClass): void {
  classEditFor.value = null
  if (!canEdit.value || next === object.defectClass || objectBusy(object)) return
  void perform(
    {
      imageId: imageOf(object),
      redo: object.members.map((member) => ({ op: 'update', id: member.id, fields: { defect_class: next } })),
      undo: object.members.map((member) => ({
        op: 'update',
        id: member.id,
        fields: { defect_class: member.defect_class },
      })),
    },
    'inspector.workspace.toast.updateFailed',
  )
}

/**
 * Save the note about the selected object - on every detection of it, so the
 * list, the 3D page and the report all read the same text. Undoable like any
 * other edit.
 */
async function saveComment(): Promise<void> {
  const object = selectedObject.value
  if (!object || commentSaving.value || !canEdit.value) return
  const next = commentDraft.value.trim() || null
  commentSaving.value = true
  const response = await perform(
    {
      imageId: imageOf(object),
      redo: object.members.map((member) => ({ op: 'update', id: member.id, fields: { comment: next } })),
      undo: object.members.map((member) => ({
        op: 'update',
        id: member.id,
        fields: { comment: member.comment ?? null },
      })),
    },
    'inspector.comment.saveFailed',
  )
  commentSaving.value = false
  if (response) {
    commentDraft.value = next ?? ''
    toasts.success(t('inspector.comment.saved'), t('inspector.comment.savedBody'))
  }
}

// ------------------------------------------------------------------ painting
/** Brush and eraser diameters, as percentages of the frame's width. */
const brushWidth = ref(1.5)
const eraseWidth = ref(2.5)

const widthPercent = computed<number>({
  get: () => (tool.value === 'erase' ? eraseWidth.value : brushWidth.value),
  set: (next) => {
    if (tool.value === 'erase') eraseWidth.value = next
    else brushWidth.value = next
  },
})

const paintSettings = computed<PaintSettings | null>(() => {
  const armed = tool.value
  if (!armed || !canEdit.value) return null
  return { mode: armed, widthNorm: widthPercent.value / 100, defectClass: activeClass.value }
})

function onPaint(stroke: PaintStroke): void {
  const imageId = activeImageId.value
  if (!canEdit.value || !imageId) return
  // The class is captured now: the highlight may change before the write runs.
  const defectClass = activeClass.value
  void enqueue(() => commitStroke(imageId, defectClass, stroke))
}

/**
 * Turn one stroke into writes on the frame it was drawn on. A brush stroke that
 * starts on an object grows it; one that starts in empty photo makes a new mask.
 * The eraser cuts every object it touches - as one undoable action.
 */
async function commitStroke(
  imageId: string,
  defectClass: DefectClass,
  stroke: PaintStroke,
): Promise<void> {
  const objects = mergeDetections(defects.value.filter((defect) => defect.image_id === imageId))
  const start = stroke.points[0]

  if (stroke.mode === 'erase') {
    const redo: LocalOp[] = []
    const undo: LocalOp[] = []
    for (const object of objects) {
      const result = paintStroke(object.rings, stroke)
      if (!result.changed) continue
      if (result.tooComplex) {
        toasts.error(t('inspector.workspace.toast.strokeTooComplex'))
        return
      }
      const ops = editOps(object, result.rings)
      redo.push(...ops.redo)
      undo.push(...ops.undo)
    }
    if (redo.length > 0) await commitEntry({ imageId, redo, undo })
    return
  }

  const target = start ? objects.find((object) => containsPoint(object.rings, start)) : undefined
  if (target) {
    const result = paintStroke(target.rings, stroke)
    if (!result.changed) return
    if (result.tooComplex) {
      toasts.error(t('inspector.workspace.toast.strokeTooComplex'))
      return
    }
    await commitEntry({ imageId, ...editOps(target, result.rings) })
    return
  }

  const result = paintStroke([], stroke)
  if (result.tooComplex) {
    toasts.error(t('inspector.workspace.toast.strokeTooComplex'))
    return
  }
  if (result.rings.length === 0) return
  // A new mask: drawn first, then recorded as "delete it" / "bring it back".
  const ref = `new:${Date.now()}:${Math.random()}`
  try {
    const response = await execute([
      { op: 'create', ref, image_id: imageId, defect_class: defectClass, mask_polygon: result.rings },
    ])
    const created = response.defects[0]
    if (created) {
      undoStack.value = [
        ...undoStack.value.slice(-(HISTORY_LIMIT - 1)),
        {
          imageId,
          redo: [{ op: 'restore', ref: created.id, row: snapshot(created) }],
          undo: [{ op: 'delete', id: created.id }],
        },
      ]
      redoStack.value = []
    }
  } catch (cause) {
    toasts.error(t('inspector.workspace.toast.paintFailed'), describeApiError(cause))
    await refreshDefects()
  }
}

/**
 * The operations that turn an object into `rings`, and back.
 *
 * The object's geometry is written to its most confident detection, and the
 * other detections it was merged from are deleted, so one object stays one
 * row. Keeping the *most confident* one matters: the object's confidence is its
 * best detection's, and keeping an arbitrary one (the first) made an erased
 * 15% crack read 2% afterwards. Emptied completely, the object is deleted.
 */
function editOps(object: MaskObject, rings: MaskRing[]): { redo: LocalOp[]; undo: LocalOp[] } {
  const restoreAll: LocalOp[] = object.members.map((member) => ({
    op: 'restore',
    ref: member.id,
    row: snapshot(member),
  }))
  if (rings.length === 0) {
    return {
      redo: object.members.map((member) => ({ op: 'delete', id: member.id })),
      undo: restoreAll,
    }
  }
  const keep = object.members.reduce((best, member) =>
    member.confidence_score > best.confidence_score ? member : best,
  )
  const rest = object.members.filter((member) => member.id !== keep.id)
  // The object stays verified only if every part of it was.
  const isVerified = object.members.every((member) => member.is_verified)
  return {
    redo: [
      { op: 'update', id: keep.id, fields: { mask_polygon: rings, is_verified: isVerified } },
      ...rest.map((member): LocalOp => ({ op: 'delete', id: member.id })),
    ],
    undo: [
      {
        op: 'update',
        id: keep.id,
        fields: { mask_polygon: keep.mask_polygon ?? [], is_verified: keep.is_verified },
      },
      // Back into the same object: its kept detection still exists.
      ...rest.map((member): LocalOp => ({
        op: 'restore',
        ref: member.id,
        row: { ...snapshot(member), join_object: true },
      })),
    ],
  }
}

async function commitEntry(entry: HistoryEntry): Promise<void> {
  try {
    await execute(entry.redo)
    undoStack.value = [...undoStack.value.slice(-(HISTORY_LIMIT - 1)), entry]
    redoStack.value = []
  } catch (cause) {
    toasts.error(t('inspector.workspace.toast.paintFailed'), describeApiError(cause))
    await refreshDefects()
  }
}

// ---------------------------------------------------------------- keyboard
/** Typing in a field keeps every key (Ctrl+Z, Ctrl+X, arrows, Enter) for the field. */
function isTextField(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false
  if (target.isContentEditable) return true
  const tag = target.tagName
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT'
}

/**
 * The letter keys the shortcuts use, with what the same physical key types on a
 * Ukrainian layout. `event.code` names the physical key and is checked first;
 * the letters are the fallback for keyboards and remote/virtual input that leave
 * `code` empty.
 */
const KEY_LETTERS: Record<string, readonly string[]> = {
  KeyZ: ['z', 'я'],
  KeyX: ['x', 'ч'],
  KeyY: ['y', 'н'],
  KeyM: ['m', 'ь'],
  KeyF: ['f', 'а'],
}

function isKey(event: KeyboardEvent, code: string): boolean {
  if (event.code) return event.code === code
  return KEY_LETTERS[code]?.includes(event.key.toLowerCase()) ?? false
}

/**
 * Workspace shortcuts. Matched on the physical key (see `isKey`), so they work
 * the same on a Ukrainian layout, where the key labelled Z types "я". Ctrl and Cmd are interchangeable, so a Mac behaves
 * like a PC. Redo is Ctrl+X as asked, plus the two usual spellings (Ctrl+Y,
 * Ctrl+Shift+Z); Ctrl+X is never taken from a text field, where it means "cut".
 */
function onKeydown(event: KeyboardEvent): void {
  if (keysOpen.value && event.key === 'Escape') {
    keysOpen.value = false
    return
  }
  if (loading.value || error.value) return
  if (lightboxOpen.value) {
    // The lightbox handles Escape itself; F closes it again.
    if (isKey(event, 'KeyF') && !event.ctrlKey && !event.metaKey && !event.altKey) {
      lightboxOpen.value = false
    }
    return
  }
  const typing = isTextField(event.target)
  const mod = event.ctrlKey || event.metaKey

  if (mod && !event.altKey) {
    if (typing) return
    const isRedo =
      (isKey(event, 'KeyZ') && event.shiftKey) || isKey(event, 'KeyY') || isKey(event, 'KeyX')
    if (isKey(event, 'KeyZ') && !event.shiftKey) {
      event.preventDefault()
      undo()
    } else if (isRedo) {
      event.preventDefault()
      redo()
    }
    return
  }
  if (typing || event.altKey || event.shiftKey) return

  const onControl =
    event.target instanceof HTMLElement && ['BUTTON', 'A'].includes(event.target.tagName)
  if (isKey(event, 'KeyM')) {
    viewMode.value = viewMode.value === 'defects' ? 'photo' : 'defects'
    return
  }
  if (isKey(event, 'KeyF')) {
    if (activeFrame.value) lightboxOpen.value = true
    return
  }
  switch (event.code || event.key) {
    case 'ArrowLeft':
      event.preventDefault()
      stepFrame(-1)
      break
    case 'ArrowRight':
      event.preventDefault()
      stepFrame(1)
      break
    case 'Enter':
    case 'NumpadEnter':
      // A focused button already answers Enter with its own click.
      if (onControl || !selectedObject.value) return
      event.preventDefault()
      toggleObjectVerified(selectedObject.value, true)
      break
    default:
  }
}

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  document.addEventListener('pointerdown', onDocumentPointer)
})
onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  document.removeEventListener('pointerdown', onDocumentPointer)
  if (statsRefreshTimer !== null) window.clearTimeout(statsRefreshTimer)
})
</script>

<template>
  <div class="flex min-h-0 flex-1 flex-col bg-slate-100">
    <!-- Header: shared with the 3D viewer, so the two views of one project
         are framed by the same chrome. The rollup is kept in sync with the
         review writes made below, without loading every detection up front. -->
    <!--
      A 3D project's totals are its cross-frame grouping, so the header reads
      them from the project rather than from this screen's per-frame rows: ten
      photos of one crack are one defect, and the reviewer's own tally would
      claim ten.
    -->
    <ProjectViewHeader
      :project="project"
      view="defects"
      :counts="project?.needs_3d_model ? undefined : counts"
    />

    <!-- Screen-level states -->
    <div
      v-if="error"
      class="m-4 flex flex-col gap-3 rounded-xl border border-red-200 bg-red-50 px-5 py-4 sm:flex-row sm:items-center sm:justify-between"
      role="alert"
    >
      <p class="text-sm text-red-800">
        <span class="font-semibold">{{ t('inspector.workspace.loadError') }}</span> {{ error }}
      </p>
      <button
        type="button"
        class="shrink-0 rounded-lg border border-red-300 bg-white px-3.5 py-2 text-sm font-medium text-red-700 transition hover:bg-red-100"
        @click="load"
      >
        {{ t('common.tryAgain') }}
      </button>
    </div>

    <div v-else-if="loading" class="flex flex-1 items-center justify-center text-slate-500">
      <AppSpinner :label="t('inspector.workspace.loading')" />
    </div>

    <!--
      Split screen. The row itself never scrolls (`overflow-hidden` at every
      breakpoint): the panel and the canvas each own their scroll area, so the
      photo keeps its place while the object list is read to its end.
    -->
    <div v-else class="flex min-h-0 flex-1 flex-col overflow-hidden lg:flex-row">
      <!-- Annotation panel: classes, tools and the objects on the current frame. -->
      <aside
        class="flex max-h-[35vh] w-full shrink-0 flex-col overflow-hidden border-b border-slate-200 bg-white lg:max-h-none lg:w-80 lg:border-r lg:border-b-0"
        :aria-label="t('inspector.workspace.annotations')"
      >
        <div class="min-h-0 flex-1 space-y-5 overflow-y-auto p-3">
          <!-- Classes -->
          <section>
            <h2 class="text-xs font-semibold tracking-wide text-slate-500 uppercase">
              {{ t('inspector.workspace.classes') }}
            </h2>
            <ul class="mt-2 space-y-1">
              <li v-for="defectClass in CLASS_ORDER" :key="defectClass">
                <button
                  type="button"
                  class="flex w-full items-center gap-2 rounded-lg border px-2.5 py-2 text-sm transition disabled:cursor-not-allowed disabled:opacity-60"
                  :class="
                    activeClass === defectClass
                      ? 'border-blue-400 bg-blue-50 text-slate-900'
                      : 'border-slate-200 bg-white text-slate-700 hover:bg-slate-50'
                  "
                  :aria-pressed="activeClass === defectClass"
                  :disabled="!canEdit"
                  @click="setClass(defectClass)"
                >
                  <span
                    class="h-2.5 w-2.5 shrink-0 rounded-full"
                    :style="{ backgroundColor: defectClassStyle(defectClass).stroke }"
                  />
                  <span class="font-medium">
                    {{ t(defectClassStyle(defectClass).labelKey) }}
                  </span>
                  <span
                    class="ml-auto rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-medium tabular-nums text-slate-600"
                  >
                    {{ classCounts[defectClass] }}
                  </span>
                </button>
              </li>
            </ul>
          </section>

          <!--
            Tools. Two labelled buttons rather than an icon-only strip, so
            "which one am I holding?" is answerable at a glance. Armed, a drag
            on the photo paints or erases; the width below sets how far it reaches.
          -->
          <section>
            <h2 class="text-xs font-semibold tracking-wide text-slate-500 uppercase">
              {{ t('inspector.workspace.tools.title') }}
            </h2>
            <div class="mt-2 grid grid-cols-2 gap-2">
              <button
                v-for="entry in TOOLS"
                :key="entry.id"
                type="button"
                class="inline-flex flex-col items-center gap-1 rounded-lg border px-2 py-2.5 text-xs font-medium transition disabled:cursor-not-allowed disabled:opacity-50"
                :class="
                  tool === entry.id
                    ? entry.id === 'erase'
                      ? 'border-rose-400 bg-rose-50 text-rose-800'
                      : 'border-blue-400 bg-blue-50 text-blue-800'
                    : 'border-slate-200 bg-white text-slate-700 hover:bg-slate-50'
                "
                :aria-pressed="tool === entry.id"
                :disabled="!canEdit || !activeFrame"
                @click="setTool(entry.id)"
              >
                <AppIcon :name="entry.icon" class="h-4 w-4" />
                {{ t(entry.labelKey) }}
              </button>
            </div>

            <div v-if="tool" class="mt-3">
              <label
                for="canvas-tool-width"
                class="flex items-center justify-between text-xs font-medium text-slate-600"
              >
                <span>{{ t('inspector.workspace.tools.width') }}</span>
                <span class="tabular-nums">{{ widthPercent.toFixed(1) }}%</span>
              </label>
              <input
                id="canvas-tool-width"
                v-model.number="widthPercent"
                type="range"
                min="0.2"
                max="10"
                step="0.1"
                class="mt-1 w-full"
                :class="tool === 'erase' ? 'accent-rose-500' : 'accent-blue-600'"
              />
            </div>

            <!-- Undo / redo of the reviewer's own edits (Ctrl+Z / Ctrl+X). -->
            <div v-if="canEdit" class="mt-3 grid grid-cols-2 gap-2" role="group" :aria-label="t('inspector.workspace.history.title')">
              <button
                type="button"
                class="inline-flex items-center justify-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40"
                :disabled="!canUndo"
                :title="`${t('inspector.workspace.history.undo')} (${MOD}+Z)`"
                @click="undo"
              >
                <AppIcon name="undo" class="h-4 w-4" />
                {{ t('inspector.workspace.history.undo') }}
              </button>
              <button
                type="button"
                class="inline-flex items-center justify-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-40"
                :disabled="!canRedo"
                :title="`${t('inspector.workspace.history.redo')} (${MOD}+X)`"
                @click="redo"
              >
                <AppIcon name="redo" class="h-4 w-4" />
                {{ t('inspector.workspace.history.redo') }}
              </button>
            </div>
          </section>

          <!-- Objects on the frame currently on screen -->
          <section>
            <div class="flex items-center gap-2">
              <h2 class="text-xs font-semibold tracking-wide text-slate-500 uppercase">
                {{ t('inspector.workspace.objects.title') }}
              </h2>
              <span
                class="rounded-full bg-slate-100 px-2 py-0.5 text-[11px] font-medium tabular-nums text-slate-600"
              >
                {{ maskObjects.length }}
              </span>
            </div>

            <!--
              The nudge to draw by hand belongs to the brush, not to the
              annotated/plain switch: flipping the overlay on is how somebody
              *looks* at a frame, and answering that with "paint over the
              damage" reads as an instruction they did not ask for. With the
              eraser armed the sentence would be wrong too, so it is the brush
              specifically.
            -->
            <p
              v-if="maskObjects.length === 0"
              class="mt-2 rounded-lg border border-dashed border-slate-300 px-3 py-4 text-center text-xs text-slate-500"
            >
              {{ t('inspector.workspace.objects.none') }}
              {{ canEdit && tool === 'brush' ? t('inspector.workspace.objects.noneHint') : '' }}
            </p>

            <ul v-else class="mt-2 space-y-1">
              <li v-for="object in maskObjects" :key="object.id" class="flex items-center gap-1.5">
                <!--
                  Two sibling buttons, never one nested in the other: an inspector
                  who tabs to "Confirm" must not walk to another object by
                  pressing it.
                -->
                <!--
                  The class badge is a button of its own (a sibling, never inside
                  the row's button): pressing it swaps the badge for a two-way
                  switch, crack <-> spalling, for the whole object.
                -->
                <div
                  v-if="classEditFor === object.id"
                  class="inline-flex shrink-0 rounded-full border border-slate-200 bg-slate-100 p-0.5"
                  role="group"
                  :aria-label="t('inspector.workspace.classSwitch.group')"
                  @keydown.esc="classEditFor = null"
                >
                  <button
                    v-for="option in CLASS_ORDER"
                    :key="option"
                    type="button"
                    class="rounded-full px-2 py-0.5 text-[11px] font-medium transition"
                    :class="
                      option === object.defectClass
                        ? 'bg-white text-slate-900 shadow-sm'
                        : 'text-slate-500 hover:text-slate-900'
                    "
                    :aria-pressed="option === object.defectClass"
                    @click="setObjectClass(object, option)"
                  >
                    {{ t(defectClassStyle(option).labelKey) }}
                  </button>
                </div>
                <button
                  v-else
                  type="button"
                  class="inline-flex shrink-0 items-center rounded-full px-2 py-0.5 text-[11px] font-medium ring-1 ring-inset transition disabled:cursor-default"
                  :class="[defectClassStyle(object.defectClass).badge, canEdit ? 'hover:ring-2' : '']"
                  :disabled="!canEdit || objectBusy(object)"
                  :title="predictedNote(object) ?? (canEdit ? t('inspector.workspace.classSwitch.change', { label: t(defectClassStyle(object.defectClass).labelKey).toLowerCase() }) : undefined)"
                  :aria-label="t('inspector.workspace.classSwitch.change', { label: t(defectClassStyle(object.defectClass).labelKey).toLowerCase() })"
                  @click="classEditFor = object.id"
                >
                  {{ t(defectClassStyle(object.defectClass).labelKey) }}
                  <span v-if="predictedNote(object)" class="ml-0.5" aria-hidden="true">*</span>
                </button>

                <button
                  type="button"
                  class="flex min-w-0 flex-1 items-center gap-2 rounded-lg px-2 py-1.5 text-left transition hover:bg-slate-50"
                  :class="
                    object.id === selectedDefectId ? 'bg-blue-50 ring-1 ring-blue-200 ring-inset' : ''
                  "
                  :aria-pressed="object.id === selectedDefectId"
                  @click="focusObject(object)"
                >
                  <span class="shrink-0 text-xs font-semibold tabular-nums text-slate-900">
                    {{ formatConfidence(objectConfidence(object)) }}
                  </span>
                  <!-- The review state as an icon with a label for screen readers:
                       the words did not fit the narrow panel and were cut off. -->
                  <span
                    v-if="objectVerified(object)"
                    class="ml-auto inline-flex shrink-0 items-center text-emerald-600"
                    :title="t('inspector.workspace.objects.verified')"
                  >
                    <AppIcon name="check" class="h-3.5 w-3.5" />
                    <span class="sr-only">{{ t('inspector.workspace.objects.verified') }}</span>
                  </span>
                  <span
                    v-else
                    class="ml-auto inline-flex shrink-0 items-center"
                    :title="t('inspector.workspace.objects.awaiting')"
                  >
                    <span class="h-2 w-2 rounded-full bg-amber-400" aria-hidden="true" />
                    <span class="sr-only">{{ t('inspector.workspace.objects.awaiting') }}</span>
                  </span>
                </button>

                <button
                  v-if="canEdit"
                  type="button"
                  class="inline-flex shrink-0 items-center rounded-md border px-1.5 py-1.5 text-[11px] font-medium transition disabled:opacity-50"
                  :class="
                    objectVerified(object)
                      ? 'border-slate-300 bg-white text-slate-600 hover:bg-slate-100'
                      : 'border-emerald-300 bg-emerald-50 text-emerald-800 hover:bg-emerald-100'
                  "
                  :disabled="objectBusy(object)"
                  :aria-label="
                    objectActionLabel(object, objectVerified(object) ? 'clear' : 'confirm')
                  "
                  @click="toggleObjectVerified(object, !objectVerified(object))"
                >
                  <AppIcon :name="objectVerified(object) ? 'close' : 'check'" class="h-3 w-3" />
                </button>

                <button
                  v-if="canEdit"
                  type="button"
                  class="inline-flex shrink-0 items-center rounded-md border border-slate-300 bg-white px-1.5 py-1.5 text-slate-500 transition hover:border-rose-300 hover:bg-rose-50 hover:text-rose-700 disabled:opacity-50"
                  :disabled="objectBusy(object)"
                  :aria-label="objectActionLabel(object, 'delete')"
                  @click="removeObject(object)"
                >
                  <AppIcon name="trash" class="h-3 w-3" />
                </button>
              </li>
            </ul>
          </section>

          <!--
            The note about the focused object. Below the list rather than in a
            dialog: an inspector reads the damage and writes about it in one
            pass, and the box belongs to the object the list has highlighted.
          -->
          <section>
            <h2 class="text-xs font-semibold tracking-wide text-slate-500 uppercase">
              {{ t('inspector.comment.title') }}
            </h2>

            <template v-if="selectedObject">
              <label for="object-comment" class="sr-only">
                {{ t('inspector.comment.label') }}
              </label>
              <textarea
                id="object-comment"
                v-model="commentDraft"
                rows="4"
                :maxlength="COMMENT_MAX"
                :placeholder="t('inspector.comment.placeholder')"
                :disabled="!canEdit"
                class="mt-2 w-full resize-y rounded-lg border border-slate-300 px-2.5 py-2 text-sm text-slate-800 transition placeholder:text-slate-400 focus:border-blue-500 focus:ring-2 focus:ring-blue-100 focus:outline-none disabled:cursor-not-allowed disabled:bg-slate-50 disabled:text-slate-500"
              />
              <p v-if="sharedPhotoCount" class="mt-1 text-[11px] leading-snug text-slate-500">
                {{ t('inspector.comment.sharedHint', { n: sharedPhotoCount }) }}
              </p>
              <div class="mt-1.5 flex items-center justify-between gap-2">
                <span class="text-[11px] tabular-nums text-slate-400">
                  {{ commentDraft.length }}/{{ COMMENT_MAX }}
                </span>
                <button
                  v-if="canEdit"
                  type="button"
                  class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
                  :disabled="!commentDirty || commentSaving"
                  @click="saveComment"
                >
                  <span
                    v-if="commentSaving"
                    class="h-3 w-3 animate-spin rounded-full border-2 border-white/40 border-t-white"
                    aria-hidden="true"
                  />
                  {{ commentSaving ? t('inspector.comment.saving') : t('inspector.comment.save') }}
                </button>
              </div>
            </template>

            <p
              v-else
              class="mt-2 rounded-lg border border-dashed border-slate-300 px-3 py-4 text-center text-xs text-slate-500"
            >
              {{ t('inspector.comment.selectObject') }}
            </p>
          </section>

        </div>

        <!--
          Keyboard help: a round blue "i" in the panel's bottom-left corner, in
          the same style as the masks button over the photo. The list opens
          upwards; another click, a click outside it or Esc closes it.
        -->
        <div class="relative shrink-0 border-t border-slate-100 px-3 py-2">
          <button
            ref="keysButton"
            type="button"
            class="inline-flex h-8 w-8 items-center justify-center rounded-full border transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-500"
            :class="
              keysOpen
                ? 'border-blue-500 bg-blue-600 text-white'
                : 'border-blue-300 bg-blue-50 text-blue-700 hover:bg-blue-100'
            "
            :aria-label="t('inspector.workspace.keys.title')"
            :title="t('inspector.workspace.keys.title')"
            :aria-expanded="keysOpen"
            aria-controls="workspace-keys"
            @click="toggleKeys"
          >
            <AppIcon name="info" class="h-4 w-4" />
          </button>
          <div
            v-if="keysOpen"
            id="workspace-keys"
            ref="keysPanel"
            role="dialog"
            :aria-label="t('inspector.workspace.keys.title')"
            class="fixed z-50 w-64 max-w-[calc(100vw-16px)] overflow-y-auto rounded-lg border border-slate-200 bg-white p-3 shadow-md"
            :style="keysStyle"
          >
            <!-- Same heading style as the panel's own sections (Classes, Tools). -->
            <h2 class="text-xs font-semibold tracking-wide text-slate-500 uppercase">
              {{ t('inspector.workspace.keys.title') }}
            </h2>
            <ul class="mt-2 space-y-1">
              <li v-for="row in shortcutRows" :key="row.label" class="flex items-center gap-2 text-xs text-slate-600">
                <span class="flex w-24 shrink-0 flex-wrap gap-1">
                  <kbd
                    v-for="key in row.keys"
                    :key="key"
                    class="rounded border border-slate-200 bg-slate-50 px-1 font-sans text-[11px] leading-4 font-medium text-slate-700"
                  >{{ key }}</kbd>
                </span>
                <span class="min-w-0 leading-4">{{ row.label }}</span>
              </li>
            </ul>
          </div>
        </div>
      </aside>

      <!-- Reviewer: the photo, its masks and the paging controls. -->
      <section
        class="relative flex min-h-0 flex-1 flex-col overflow-hidden bg-slate-950"
        :aria-label="t('inspector.workspace.review')"
      >
        <FrameReviewer
          :frames="visibleFrames"
          :index="visibleIndex"
          :objects="maskObjects"
          :view-mode="viewMode"
          :active-defect-id="selectedDefectId"
          :paint="paintSettings"
          :filter="frameFilter"
          :empty-title="categoryEmpty ? t('inspector.workspace.filter.emptyTitle') : undefined"
          :empty-body="categoryEmpty ? t('inspector.workspace.filter.emptyBody') : undefined"
          @select="selectFrame"
          @set-view="setView"
          @set-filter="frameFilter = $event"
          @fullscreen="lightboxOpen = true"
          @focus="focusObject"
          @paint="onPaint"
        />
      </section>

      <!-- The original, full resolution, full screen (F); zoom and pan inside. -->
      <PhotoLightbox
        v-if="lightboxOpen && activeFrame"
        :src="activeFrame.imageUrl ?? activeFrame.previewUrl"
        :shapes="lightboxShapes"
        :title="activeFrame.filePath"
        :initial-view="viewMode"
        zoomable
        @close="lightboxOpen = false"
      />
    </div>
  </div>
</template>
