<script setup lang="ts">
/**
 * The 3D model page: this project's building, reconstructed by the worker.
 *
 * The worker builds the model on its own at the end of an analysis run, with
 * NodeODM. This page starts one through `POST /model3d` only where there is
 * something to recover from: "Rebuild" appears when the last build failed or
 * went stale (with a confirmation when it would replace a stored model), and
 * "Build" when no build ever ran. A ready or running model offers no button -
 * rebuilding a good mesh takes hours and was only ever pressed by mistake. The
 * page shows the stage the server is at - building with a percentage, the
 * failure, or "not built yet" - and the mesh once one is stored.
 *
 * While a build runs, and for a short while after it ends (the worker re-maps
 * the confirmed defects onto the new mesh), the page re-reads the project, the
 * model and the defect patches every few seconds, so progress and patches
 * appear without a reload. Polling stops when there is nothing to wait for
 * and when the page is left.
 */

import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink, useRoute } from 'vue-router'

import { ApiError, describeApiError } from '@/api/client'
import {
  applyDefectBatch,
  buildProjectModel3D,
  getProject,
  getProjectDefectPhoto,
  getProjectModel3D,
  getProjectModel3DDefects,
} from '@/api/projects'
import AppIcon from '@/components/AppIcon.vue'
import AppSpinner from '@/components/AppSpinner.vue'
import ProjectViewHeader from '@/components/ProjectViewHeader.vue'
import DefectMaskOverlay from '@/components/workspace/DefectMaskOverlay.vue'
import PhotoLightbox from '@/components/workspace/PhotoLightbox.vue'
import ModelViewer from '@/components/workspace/ModelViewer.vue'
import { useToasts } from '@/composables/useToasts'
import { ROUTE_NAMES } from '@/router/routes/names'
import { useAuthStore } from '@/stores/auth'
import type {
  Defect,
  DefectGroup3D,
  Project,
  ProjectDefectGroups3D,
  ProjectModel3D,
} from '@/types/api'
import { defectClassStyle, type MaskShape } from '@/utils/defects'

/** How often the page re-reads the project while there is something to wait for. */
const POLL_MS = 5_000
/**
 * Extra reads after a build ends: the worker re-maps the confirmed defects onto
 * the new mesh right after it, which takes up to about a minute.
 */
const AFTER_BUILD_POLLS = 12

const route = useRoute()
const auth = useAuthStore()
const toasts = useToasts()
const { t } = useI18n()

/** An Admin may read a project but does not annotate or rebuild one (the API agrees). */
const canEdit = computed(() => auth.isInspector)

const projectId = computed(() => String(route.params.projectId ?? ''))

const project = ref<Project | null>(null)
const serverModel = ref<ProjectModel3D | null>(null)
const serverDefects = ref<ProjectDefectGroups3D | null>(null)
const loading = ref(true)
const error = ref<string | null>(null)

/** The URL the last refresh was for, so a failed load is refreshed once. */
const refreshedFor = ref<string | null>(null)

let pollTimer: number | null = null
let afterBuildPolls = 0
let left = false

/** The model the viewer renders, or null until the worker has stored one. */
const modelUrl = computed(() => serverModel.value?.url ?? null)

/** The projected patches; empty is a valid state for a project with none. */
const defectGroups = computed(() => serverDefects.value?.groups ?? [])

/** The worker has a build in flight: the flag is set until it finishes. */
const building = computed(() => project.value?.model3d_requested_at != null)

/** The last build failed (and none is running now). */
const hasError = computed(() => !building.value && !!project.value?.model3d_error)

const progress = computed(() => project.value?.model3d_progress ?? null)

/**
 * Map a failure reason to one of the translated sentences in `model3d.errors`.
 *
 * The worker and the API write their reasons in English for the log; the
 * sentence is chosen by what the reason says, and the original stays available
 * under "Details". Shared by the failed state and the toast of a refused start,
 * so the same cause reads the same way in both.
 */
function errorKeyFor(reason: string): string {
  const raw = reason.toLowerCase()
  return raw.includes('frame(s) are stored') || raw.includes('needs at least')
    ? 'tooFewFrames'
    : raw.includes('could not be downloaded')
      ? 'download'
      : raw.includes('timed out')
        ? 'timeout'
        : raw.includes('stopped reporting progress')
          ? 'stale'
          : raw.includes('unexpected error')
            ? 'unexpected'
            : raw.includes('did not finish') || raw.includes('produced no model')
              ? 'reconstruction'
              : 'generic'
}

const errorSentence = computed(() =>
  t(`inspector.model3d.errors.${errorKeyFor(project.value?.model3d_error ?? '')}`),
)

async function refresh(): Promise<void> {
  const id = projectId.value
  if (!id) return
  try {
    const [loadedProject, loadedModel, loadedDefects] = await Promise.all([
      getProject(id),
      getProjectModel3D(id).catch((cause: unknown) => {
        if (cause instanceof ApiError && cause.isNotFound) return null
        throw cause
      }),
      getProjectModel3DDefects(id).catch((cause: unknown) => {
        if (cause instanceof ApiError && cause.isNotFound) return null
        throw cause
      }),
    ])
    if (left) return
    const wasBuilding = building.value
    project.value = loadedProject
    // A new URL for the *same* model (re-signed) must not remount the viewer.
    if (loadedModel?.id !== serverModel.value?.id || !serverModel.value) {
      serverModel.value = loadedModel
    }
    serverDefects.value = loadedDefects
    error.value = null
    if (wasBuilding && !building.value) afterBuildPolls = AFTER_BUILD_POLLS
  } catch (cause) {
    error.value = describeApiError(cause)
  } finally {
    loading.value = false
  }
}

/** Keep reading while a build runs or its re-mapping may still land; then stop. */
function schedule(): void {
  if (pollTimer !== null) window.clearTimeout(pollTimer)
  pollTimer = null
  if (left) return
  if (!building.value) {
    if (afterBuildPolls <= 0) return
    afterBuildPolls -= 1
  }
  pollTimer = window.setTimeout(async () => {
    await refresh()
    schedule()
  }, POLL_MS)
}

onMounted(async () => {
  if (!projectId.value) {
    error.value = t('inspector.model3d.missingId')
    loading.value = false
    return
  }
  await refresh()
  schedule()
})

// ------------------------------------------------------------------- build
const starting = ref(false)
const confirmOpen = ref(false)
const confirmButton = ref<HTMLButtonElement | null>(null)
let confirmOpener: HTMLElement | null = null

/** Build or rebuild: a rebuild that would replace a stored model asks first. */
function requestBuild(): void {
  if (!canEdit.value || starting.value || building.value) return
  if (modelUrl.value) {
    confirmOpener = document.activeElement instanceof HTMLElement ? document.activeElement : null
    confirmOpen.value = true
    void nextTick(() => confirmButton.value?.focus())
    return
  }
  void startBuild()
}

function closeConfirm(): void {
  confirmOpen.value = false
  confirmOpener?.focus()
  confirmOpener = null
}

async function startBuild(): Promise<void> {
  confirmOpen.value = false
  confirmOpener = null
  starting.value = true
  try {
    project.value = await buildProjectModel3D(projectId.value)
    schedule()
  } catch (cause) {
    // A refused start (e.g. too few frames) carries the API's English reason;
    // a known one is shown as the same translated sentence as the failed state.
    const key = cause instanceof ApiError && cause.status < 500 ? errorKeyFor(cause.message) : 'generic'
    toasts.error(
      t('inspector.model3d.actions.startFailed'),
      key === 'generic' ? describeApiError(cause) : t(`inspector.model3d.errors.${key}`),
    )
  } finally {
    starting.value = false
  }
}

// ------------------------------------------------------------- photo panel
/** The patch whose photo is open, or null while the panel is closed. */
const selectedGroup = ref<DefectGroup3D | null>(null)
const photo = ref<Defect | null>(null)
const photoLoading = ref(false)
const photoError = ref<string | null>(null)
/** The photo is being read full screen (the original), where it can be zoomed. */
const photoExpanded = ref(false)

/** The note about the damage whose photo is open, as it sits in the editor. */
const commentDraft = ref('')
const commentSaving = ref(false)
/** Mirrors the API's cap, so the counter and the server agree. */
const COMMENT_MAX = 2000

let photoRequest = 0

const selectedStyle = computed(() =>
  selectedGroup.value ? defectClassStyle(selectedGroup.value.defect_class) : null,
)

const photoShapes = computed<MaskShape[]>(() => {
  const defect = photo.value
  if (!defect) return []
  return [
    {
      rings: defect.mask_polygon ?? [],
      defectClass: defect.defect_class,
      active: true,
      id: defect.id,
    },
  ]
})

/** Open the photo that shows one 3D patch best (the server picks it). */
async function openDefectPhoto(group: DefectGroup3D): Promise<void> {
  const request = ++photoRequest
  selectedGroup.value = group
  photo.value = null
  photoExpanded.value = false
  photoError.value = null
  photoLoading.value = true
  try {
    const loaded = await getProjectDefectPhoto(projectId.value, group.id)
    if (request !== photoRequest) return
    photo.value = loaded
  } catch (cause) {
    if (request !== photoRequest) return
    photoError.value = describeApiError(cause)
  } finally {
    if (request === photoRequest) photoLoading.value = false
  }
}

function closeDefectPhoto(): void {
  photoRequest += 1
  photoExpanded.value = false
  selectedGroup.value = null
  photo.value = null
  photoError.value = null
  photoLoading.value = false
}

watch(
  () => photo.value?.id ?? null,
  () => {
    commentDraft.value = photo.value?.comment ?? ''
  },
  { immediate: true },
)

const commentDirty = computed(
  () => commentDraft.value.trim() !== (photo.value?.comment ?? '').trim(),
)

// ---------------------------------------------------------------- comments
/**
 * Save the note of the physical defect: one batch request that writes the same
 * text to every mask of the group, on every photo - so the 2D reviewer, this
 * page and the report all read it. An empty text clears all of them. The editor
 * opened with every distinct note the photos carried (one per line), so saving
 * turns them into the one shared text without losing any.
 */
async function saveComment(): Promise<void> {
  const current = photo.value
  const group = selectedGroup.value
  if (!current || !group || commentSaving.value || !canEdit.value) return
  const value = commentDraft.value.trim() || null
  const ids = current.group_defect_ids?.length ? current.group_defect_ids : [current.id]
  commentSaving.value = true
  try {
    await applyDefectBatch(
      projectId.value,
      ids.map((id) => ({ op: 'update' as const, id, comment: value })),
    )
    if (photo.value?.id === current.id) {
      photo.value = { ...photo.value, comment: value }
      commentDraft.value = value ?? ''
    }
    // The defect list shows the note too.
    if (serverDefects.value) {
      serverDefects.value = {
        ...serverDefects.value,
        groups: serverDefects.value.groups.map((item) =>
          item.id === group.id ? { ...item, comment: value } : item,
        ),
      }
    }
    toasts.success(t('inspector.comment.saved'), t('inspector.comment.savedBody'))
  } catch (cause) {
    toasts.error(t('inspector.comment.saveFailed'), describeApiError(cause))
  } finally {
    commentSaving.value = false
  }
}

/** Escape closes the rebuild confirmation. */
function onKeydown(event: KeyboardEvent): void {
  if (confirmOpen.value && event.key === 'Escape') closeConfirm()
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onBeforeUnmount(() => {
  left = true
  window.removeEventListener('keydown', onKeydown)
  if (pollTimer !== null) window.clearTimeout(pollTimer)
  pollTimer = null
})

/**
 * The viewer could not load the mesh. A stored mesh's signed URL expires after an
 * hour, and a page left open past that finds its URL dead - so ask the API for a
 * fresh one, once per URL. Retrying the same URL would only repeat the failure.
 */
async function onViewerFailed(): Promise<void> {
  const current = modelUrl.value
  if (!current || refreshedFor.value === current) return
  refreshedFor.value = current
  try {
    serverModel.value = await getProjectModel3D(projectId.value)
  } catch {
    // Keep the failure on screen: there is no better URL to fall back to.
  }
}
</script>

<template>
  <div class="flex min-h-0 flex-1 flex-col bg-slate-100">
    <!-- The project's own header, shared with the 2D workspace. -->
    <ProjectViewHeader :project="project" view="model" />

    <div
      v-if="error && project === null"
      class="m-4 flex flex-col gap-3 rounded-xl border border-red-200 bg-red-50 px-5 py-4 sm:flex-row sm:items-center sm:justify-between"
      role="alert"
    >
      <p class="text-sm text-red-800">
        <span class="font-semibold">{{ t('inspector.model3d.loadError') }}</span> {{ error }}
      </p>
      <RouterLink
        :to="{ name: ROUTE_NAMES.dashboard }"
        class="shrink-0 rounded-lg border border-red-300 bg-white px-3.5 py-2 text-sm font-medium text-red-700 transition hover:bg-red-100"
      >
        {{ t('inspector.model3d.back') }}
      </RouterLink>
    </div>

    <div v-else-if="loading" class="flex flex-1 items-center justify-center text-slate-500">
      <AppSpinner :label="t('inspector.model3d.loading')" />
    </div>

    <!-- The mesh, and nothing else: keyed by URL, so a later build mounts a fresh viewer. -->
    <div v-else-if="modelUrl" class="relative min-h-0 flex-1">
      <!-- Keyed by the model's id, not its URL: the URL is re-signed on every
           poll, and remounting the viewer for that would reload the mesh. -->
      <ModelViewer
        :key="serverModel?.id ?? modelUrl"
        :url="modelUrl"
        :defect-groups="defectGroups"
        :selected-group-id="selectedGroup?.id ?? null"
        @select="openDefectPhoto"
        @failed="onViewerFailed"
      >
        <!--
          Top of the left column: a build replacing this model, or why the last
          one failed. A ready model shows nothing here - and has no rebuild.
        -->
        <template #status>
          <div
            v-if="building"
            class="flex shrink-0 items-center gap-2 rounded-xl border border-white/10 bg-slate-950/80 px-3.5 py-2.5 text-xs font-medium text-slate-100 shadow-lg backdrop-blur-sm"
            role="status"
          >
            <span class="h-3.5 w-3.5 shrink-0 animate-spin rounded-full border-2 border-white/30 border-t-white" aria-hidden="true" />
            {{
              progress === null
                ? t('inspector.model3d.state.building.chipWaiting')
                : t('inspector.model3d.state.building.chip', { percent: progress })
            }}
          </div>
          <section
            v-else-if="hasError"
            class="shrink-0 rounded-xl border border-red-400/30 bg-slate-950/85 px-3.5 py-3 text-slate-200 shadow-lg backdrop-blur-sm"
            role="alert"
          >
            <p class="flex items-center gap-2 text-xs font-semibold text-red-300">
              <AppIcon name="alert" class="h-3.5 w-3.5 shrink-0" />
              {{ t('inspector.model3d.state.failed.keptTitle') }}
            </p>
            <p class="mt-1.5 text-xs leading-snug text-slate-300">
              {{ errorSentence }} {{ t('inspector.model3d.state.failed.keptBody') }}
            </p>
            <details class="mt-1.5 text-[11px] text-slate-400">
              <summary class="cursor-pointer select-none">
                {{ t('inspector.model3d.state.failed.details') }}
              </summary>
              <p class="mt-1 rounded-md bg-white/5 p-1.5 font-mono break-words">{{ project?.model3d_error }}</p>
            </details>
            <button
              v-if="canEdit && project?.needs_3d_model"
              type="button"
              class="mt-2.5 inline-flex w-full items-center justify-center gap-1.5 rounded-lg bg-blue-600 px-2.5 py-1.5 text-xs font-semibold text-white transition hover:bg-blue-500 disabled:opacity-60 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-400"
              :disabled="starting"
              @click="requestBuild"
            >
              <AppIcon name="refresh" class="h-3.5 w-3.5" />
              {{ starting ? t('inspector.model3d.actions.starting') : t('inspector.model3d.actions.rebuild') }}
            </button>
          </section>
        </template>

        <!-- The open defect: the frame where it is largest, and its note. -->
        <template #details>
          <aside
            v-if="selectedGroup"
            class="shrink-0 rounded-xl border border-white/15 bg-slate-950/90 text-slate-100 shadow-xl backdrop-blur-sm"
          >
            <header class="flex items-center gap-2 px-3.5 py-2.5">
              <span
                class="h-2.5 w-2.5 shrink-0 rounded-full ring-2 ring-white/20"
                :style="{ backgroundColor: selectedStyle?.stroke }"
              />
              <span class="flex-1 truncate text-xs font-semibold">
                {{ t(selectedStyle?.labelKey ?? 'defectClass.crack') }}
              </span>
              <button
                type="button"
                class="rounded-md p-1 text-slate-300 transition hover:bg-white/10 hover:text-white"
                :aria-label="t('inspector.model3d.photo.close')"
                @click="closeDefectPhoto"
              >
                <AppIcon name="close" class="h-4 w-4" />
              </button>
            </header>

            <div class="px-3.5 pb-3">
              <p v-if="photoLoading" class="py-6 text-center text-xs text-slate-300">
                {{ t('inspector.model3d.photo.loading') }}
              </p>
              <p v-else-if="photoError" class="py-4 text-xs leading-snug text-amber-300">
                {{ t('inspector.model3d.photo.failed') }}
              </p>
              <template v-else-if="photo">
                <!-- The card is a pointer, not a reading surface: a click opens it full screen. -->
                <button
                  type="button"
                  class="group relative block w-full cursor-pointer overflow-hidden rounded-lg ring-1 ring-white/10 transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-400"
                  :aria-label="t('inspector.model3d.photo.expand')"
                  :title="t('inspector.model3d.photo.expand')"
                  @click="photoExpanded = true"
                >
                  <!-- The preview (~0.7 MB); the original is for the full-screen view. -->
                  <DefectMaskOverlay
                    :src="photo.preview_url ?? photo.image_url"
                    :fallback-src="photo.image_url"
                    :shapes="photoShapes"
                    fit="width"
                    dim
                    :alt="photo.image_file_path"
                    :empty-label="t('inspector.model3d.photo.failed')"
                  />
                  <span
                    class="pointer-events-none absolute inset-0 flex items-center justify-center bg-slate-950/0 opacity-0 transition group-hover:bg-slate-950/30 group-hover:opacity-100"
                  >
                    <span class="rounded-full bg-slate-950/70 p-2 text-slate-100">
                      <AppIcon name="expand" class="h-4 w-4" />
                    </span>
                  </span>
                </button>
                <p class="mt-2 truncate text-[11px] text-slate-400" :title="photo.image_file_path">
                  {{ photo.image_file_path }}
                </p>
              </template>

              <!-- The note about this damage: the same column the 2D reviewer edits. -->
              <div
                v-if="photo && !photoLoading && !photoError"
                class="mt-3 border-t border-white/10 pt-2.5"
              >
                <label
                  for="defect-comment"
                  class="text-[11px] font-semibold tracking-wide text-slate-400 uppercase"
                >
                  {{ t('inspector.comment.title') }}
                </label>
                <textarea
                  id="defect-comment"
                  v-model="commentDraft"
                  rows="3"
                  :maxlength="COMMENT_MAX"
                  :placeholder="t('inspector.comment.placeholder')"
                  :disabled="!canEdit"
                  class="mt-1.5 w-full resize-y rounded-lg border border-white/15 bg-white/5 px-2 py-1.5 text-xs text-slate-100 transition placeholder:text-slate-500 focus:border-blue-400 focus:outline-none disabled:cursor-not-allowed disabled:text-slate-400"
                />
                <div class="mt-1.5 flex items-center justify-between gap-2">
                  <span class="text-[10px] tabular-nums text-slate-500">
                    {{ commentDraft.length }}/{{ COMMENT_MAX }}
                  </span>

                  <button
                    v-if="canEdit"
                    type="button"
                    class="inline-flex items-center gap-1.5 rounded-md bg-blue-600 px-2.5 py-1 text-[11px] font-semibold text-white transition hover:bg-blue-500 disabled:cursor-not-allowed disabled:opacity-50"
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
              </div>
            </div>
          </aside>
        </template>
      </ModelViewer>

      <PhotoLightbox
        v-if="photoExpanded && photo"
        :src="photo.image_url ?? photo.preview_url ?? null"
        zoomable
        :shapes="photoShapes"
        :title="t(selectedStyle?.labelKey ?? 'defectClass.crack')"
        :subtitle="photo.image_file_path"
        @close="photoExpanded = false"
      />
    </div>

    <!-- No mesh yet: the stage the worker is at, and what the user waits for. -->
    <div
      v-else
      class="flex min-h-0 flex-1 items-center justify-center overflow-y-auto bg-slate-100 p-6"
    >
      <div
        class="flex w-full max-w-lg flex-col items-center gap-4 rounded-2xl border border-slate-200 bg-white px-8 py-10 text-center shadow-sm"
      >
        <template v-if="project && !project.needs_3d_model">
          <span
            class="inline-flex h-14 w-14 items-center justify-center rounded-2xl border border-slate-200 bg-slate-50"
          >
            <AppIcon name="cube" class="h-7 w-7 text-slate-400" />
          </span>
          <h2 class="text-base font-semibold text-slate-900">
            {{ t('inspector.model3d.notRequested.title') }}
          </h2>
          <p class="max-w-md text-sm text-slate-600">
            {{ t('inspector.model3d.notRequested.body') }}
          </p>
          <RouterLink
            :to="{ name: ROUTE_NAMES.projectWorkspace, params: { projectId } }"
            class="mt-1 inline-flex items-center gap-1.5 rounded-lg border border-slate-300 px-3.5 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-100"
          >
            <AppIcon name="image" class="h-4 w-4" />
            {{ t('inspector.model3d.review2d') }}
          </RouterLink>
        </template>

        <template v-else-if="building">
          <span
            class="inline-flex h-14 w-14 animate-pulse items-center justify-center rounded-2xl border border-blue-200 bg-blue-50"
          >
            <AppIcon name="cube" class="h-7 w-7 text-blue-500" />
          </span>
          <h2 class="text-base font-semibold text-slate-900">
            {{ t('inspector.model3d.state.building.title') }}
          </h2>
          <p class="max-w-md text-sm text-slate-600">
            {{ t('inspector.model3d.state.building.body') }}
          </p>
          <div class="w-full space-y-2">
            <div class="flex items-center justify-between text-sm">
              <span class="font-medium text-slate-800">{{ t('inspector.model3d.state.building.stage') }}</span>
              <span class="font-mono text-slate-500 tabular-nums">{{ progress ?? 0 }}%</span>
            </div>
            <div
              class="h-2.5 w-full overflow-hidden rounded-full bg-slate-200 ring-1 ring-slate-300/70 ring-inset"
              role="progressbar"
              aria-valuemin="0"
              aria-valuemax="100"
              :aria-valuenow="progress ?? 0"
              :aria-label="t('inspector.model3d.state.building.stage')"
            >
              <div
                class="h-full rounded-full bg-gradient-to-r from-blue-600 to-blue-400 transition-[width] duration-700 ease-out"
                :style="{ width: `${progress ?? 0}%` }"
              />
            </div>
          </div>
        </template>

        <template v-else-if="hasError">
          <span
            class="inline-flex h-14 w-14 items-center justify-center rounded-2xl border border-red-200 bg-red-50"
          >
            <AppIcon name="cube" class="h-7 w-7 text-red-500" />
          </span>
          <h2 class="text-base font-semibold text-slate-900">
            {{ t('inspector.model3d.state.failed.title') }}
          </h2>
          <p class="max-w-md text-sm text-slate-600">{{ errorSentence }}</p>
          <!-- The worker's own wording, for whoever has to fix it. -->
          <details class="w-full max-w-md text-left text-xs text-slate-500">
            <summary class="cursor-pointer select-none text-slate-600">
              {{ t('inspector.model3d.state.failed.details') }}
            </summary>
            <p class="mt-1.5 rounded-lg bg-slate-50 p-2 font-mono break-words">{{ project?.model3d_error }}</p>
          </details>
        </template>

        <template v-else-if="project">
          <span
            class="inline-flex h-14 w-14 items-center justify-center rounded-2xl border border-slate-200 bg-slate-50"
          >
            <AppIcon name="cube" class="h-7 w-7 text-slate-400" />
          </span>
          <h2 class="text-base font-semibold text-slate-900">
            {{ t('inspector.model3d.state.notStarted.title') }}
          </h2>
          <p class="max-w-md text-sm text-slate-600">
            {{ t('inspector.model3d.state.notStarted.body') }}
          </p>
        </template>

        <!-- "Rebuild" after a failure, "Build" when no build ever ran. -->
        <button
          v-if="project?.needs_3d_model && !building && canEdit"
          type="button"
          class="mt-1 inline-flex items-center gap-2 rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white shadow-sm transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-blue-400 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600"
          :disabled="starting"
          @click="requestBuild"
        >
          <span
            v-if="starting"
            class="h-4 w-4 animate-spin rounded-full border-2 border-white/40 border-t-white"
            aria-hidden="true"
          />
          <AppIcon v-else :name="hasError ? 'refresh' : 'cube'" class="h-4 w-4" />
          {{
            starting
              ? t('inspector.model3d.actions.starting')
              : hasError
                ? t('inspector.model3d.actions.rebuild')
                : t('inspector.model3d.actions.build')
          }}
        </button>
      </div>
    </div>

    <!--
      Rebuild confirmation, in the site's dialog style (as the dashboard's
      shooting rules): focus on the primary button, so Enter confirms; Esc, a
      click outside or Cancel closes it.
    -->
    <div
      v-if="confirmOpen"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4"
      @click.self="closeConfirm"
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="rebuild-title"
        aria-describedby="rebuild-body"
        class="w-full max-w-md rounded-2xl border border-slate-200 bg-white p-6 shadow-xl"
      >
        <h2 id="rebuild-title" class="text-base font-semibold text-slate-900">
          {{ t('inspector.model3d.confirmRebuild.title') }}
        </h2>
        <p id="rebuild-body" class="mt-2 text-sm text-slate-600">
          {{ t('inspector.model3d.confirmRebuild.body') }}
        </p>
        <div class="mt-6 flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
          <button
            type="button"
            class="rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600"
            @click="closeConfirm"
          >
            {{ t('common.cancel') }}
          </button>
          <button
            ref="confirmButton"
            type="button"
            class="inline-flex items-center justify-center rounded-lg bg-blue-600 px-4 py-2 text-sm font-semibold text-white shadow-sm transition hover:bg-blue-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600"
            @click="startBuild"
          >
            {{ t('inspector.model3d.confirmRebuild.confirm') }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
