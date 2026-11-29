<script setup lang="ts">
/**
 * Wizard step 3: the pipeline's progress.
 *
 * Polls one endpoint every few seconds: the status counters
 * (`GET /projects/{id}/images/stats` - a single aggregate query, not a page of
 * rows). There is deliberately no per-frame strip here any more: a project can
 * hold thousands of frames, so a page of coloured chips can only ever be a
 * partial picture next to counters that are exact.
 *
 * Polling stops when the pipeline is done, when the project is stopped and while
 * the tab is hidden; coming back to the tab refreshes immediately. A failed
 * request does *not* stop it: the screen retries on the next tick and shows the
 * error inline, reporting it **once per outage** rather than once per attempt -
 * so a transient blip costs one message instead of a wall of them, and a screen
 * nobody can nudge back to life does not have to be nudged.
 *
 * This is also the only screen that can stop the pipeline, and the only one that
 * can start it again. Both are ordinary API calls: stopping raises a flag the
 * worker reads between frames, and resuming is `POST /start-processing`, which
 * clears that flag and queues the frames the stopped run handed back. Nothing is
 * lost either way - the frames already analysed keep their results.
 *
 * After a stop, polling continues only until the worker has handed its claimed
 * frames back (nothing left in `processing`), and then switches off: from there
 * the state changes only when the user acts. Stopping the timer at the click
 * itself froze the counters mid-batch - "9 analysing, 0%" for a project whose
 * worker had already finished four frames and released the other five.
 *
 * For a 3D project the screen also follows the reconstruction, which the worker
 * starts after the last frame: the project row is re-read on each tick and its
 * build state (`model3d_*`, `stats.has_model3d`) is shown as its own line, so
 * "analysis finished" is never mistaken for "everything finished".
 */

import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink, useRoute } from 'vue-router'

import AppIcon from '@/components/AppIcon.vue'
import { ApiError, describeApiError } from '@/api/client'
import {
  getProject,
  getProjectImageStats,
  retryFailedFrames,
  startProjectProcessing,
  stopProjectProcessing,
} from '@/api/projects'
import { ROUTE_NAMES } from '@/router/routes/names'
import { useToasts } from '@/composables/useToasts'
import { useWizardStore } from '@/stores/wizard'
import { IMAGE_STATUS_ORDER, type ImageStatus, type ProjectImageStats } from '@/types/api'
import { formatTime } from '@/utils/format'

/** 4 s: fast enough to feel live, slow enough to leave the API alone. */
const POLL_MS = 4_000
/** Roughly 32 s of no change before the "is the worker running?" hint appears. */
const UNCHANGED_POLLS_BEFORE_HINT = 8
/**
 * Ticks to wait, after the frames are done, for a 3D build to show up. The
 * worker queues it right after the last frame, so it normally appears within a
 * tick or two; one that never does (NodeODM disabled, too few frames) must not
 * keep this screen polling forever.
 */
const MODEL3D_START_GRACE_POLLS = 15

/**
 * The four frame states, as catalogue keys rather than copy.
 *
 * The keys are the workspace's *on purpose*: a frame that is `processing` reads
 * the same here, on the carousel strip and in the frame status chip, because it
 * is one state of one row - a second set of labels is how the same state starts
 * being called "Processing" on one screen and "Analysing" on another.
 */
const STATUS_META: Record<ImageStatus, { labelKey: string; tile: string; dot: string }> = {
  pending: {
    labelKey: 'inspector.workspace.frame.status.pending',
    tile: 'border-slate-200 bg-white',
    dot: 'bg-status-pending',
  },
  processing: {
    labelKey: 'inspector.workspace.frame.status.processing',
    tile: 'border-blue-200 bg-blue-50/60',
    dot: 'bg-status-processing',
  },
  completed: {
    labelKey: 'inspector.workspace.frame.status.completed',
    tile: 'border-emerald-200 bg-emerald-50/60',
    dot: 'bg-status-completed',
  },
  failed: {
    labelKey: 'inspector.workspace.frame.status.failed',
    tile: 'border-red-200 bg-red-50/60',
    dot: 'bg-status-failed',
  },
}

const route = useRoute()
const wizard = useWizardStore()
const toast = useToasts()
const { t } = useI18n()

const stats = ref<ProjectImageStats | null>(null)
const lastUpdated = ref<Date | null>(null)
const pollError = ref<string | null>(null)
/** Which pipeline button has a request in flight, so both can be disabled. */
const busyAction = ref<'stop' | 'resume' | 'retry' | null>(null)

/**
 * The interval handle, as a ref.
 *
 * It has to be reactive: `isPolling` is derived from it and the status line is
 * rendered from `isPolling`. A plain variable would be invisible to the
 * reactivity system, and a `computed` with no reactive dependency is evaluated
 * once and cached forever - so the label would freeze on whatever it said first.
 */
const timer = ref<number | null>(null)
let controller: AbortController | null = null
let inFlight = false
let unchangedPolls = 0
let previousSignature = ''
/** Ticks spent waiting for a 3D build to appear after the frames settled. */
const model3dWaitPolls = ref(0)
/** True while the last poll attempt failed, so an outage is reported once. */
let reportedFailure = false

const projectId = computed<string | null>(() => {
  const raw = route.params.projectId
  const fromRoute = Array.isArray(raw) ? raw[0] : raw
  return typeof fromRoute === 'string' && fromRoute.length > 0 ? fromRoute : wizard.projectId
})

const loadFailed = computed(() => wizard.status === 'error')
const total = computed(() => stats.value?.total ?? 0)
const processed = computed(() => (stats.value?.completed ?? 0) + (stats.value?.failed ?? 0))
const percent = computed(() => (total.value === 0 ? 0 : Math.round((processed.value / total.value) * 100)))
/** Terminal: nothing left to wait for. Also true for an empty project. */
const isSettled = computed(
  () => stats.value !== null && stats.value.pending === 0 && stats.value.processing === 0,
)
const hasFailures = computed(() => (stats.value?.failed ?? 0) > 0)
const isPolling = computed(() => timer.value !== null)

/**
 * Where the 3D reconstruction is, for a project that asked for one.
 *
 * Read in the order the states override each other: a running build, then the
 * last build's error, then an existing mesh. "waiting" is the short gap between
 * the last analysed frame and the worker starting the build; "notStarted" is
 * that gap lasting too long to keep polling for.
 */
const model3dState = computed<
  'waiting' | 'building' | 'ready' | 'failed' | 'notStarted' | null
>(() => {
  const project = wizard.project
  if (project === null || !project.needs_3d_model) return null
  if (project.model3d_requested_at !== null) return 'building'
  if (project.model3d_error !== null) return 'failed'
  if (project.stats.has_model3d) return 'ready'
  if (!isSettled.value || isPaused.value) return null
  return model3dWaitPolls.value >= MODEL3D_START_GRACE_POLLS ? 'notStarted' : 'waiting'
})

const model3dLabel = computed(() => {
  const state = model3dState.value
  if (state === null) return ''
  const progress = wizard.project?.model3d_progress
  if (state === 'building' && progress != null) {
    return t('inspector.wizard.step3.model3d.buildingPercent', { percent: progress })
  }
  return t(`inspector.wizard.step3.model3d.${state}`)
})

/** Nothing left to wait for: the frames are done and so is any 3D build. */
const isDone = computed(
  () => isSettled.value && model3dState.value !== 'building' && model3dState.value !== 'waiting',
)

/** Frames whose defects were fabricated: the results on this project are not real. */
const syntheticFrames = computed(() => stats.value?.synthetic ?? 0)

/**
 * The user has stopped this project.
 *
 * Read from the project the API returned, not from local component state: the
 * flag is what the worker obeys, so the screen has to agree with it rather than
 * with what a click did. `loadProject` keeps it fresh across a reload, and the
 * stop/resume handlers adopt the server's answer deliberately.
 */
const isPaused = computed(() => wizard.project?.processing_stopped_at != null)
/** Frames a resume would actually pick up. */
const remaining = computed(() => (stats.value?.pending ?? 0) + (stats.value?.processing ?? 0))
/** Offered only while there is something to interrupt. */
const canStop = computed(() => total.value > 0 && !isSettled.value && !isPaused.value)
/** A stopped project with no frames left has nothing to resume. */
const canResume = computed(() => isPaused.value && remaining.value > 0)
/**
 * Frames this session stored but never queued for analysis.
 *
 * Reachable honestly: the trigger is its own call now, so a broker outage, a
 * closed tab or a failed `POST /start-processing` all leave stored frames that
 * nothing is going to pick up. Saying so is better than an empty progress bar.
 */
const unqueuedFrames = computed(() => wizard.storedFrames > 0 && !wizard.isQueued)
const stalledHint = computed(
  () =>
    !isSettled.value &&
    !isPaused.value &&
    total.value > 0 &&
    unchangedPolls >= UNCHANGED_POLLS_BEFORE_HINT,
)

/**
 * The sentence under the title, chosen by what this project actually produces.
 *
 * Three combinations are reachable: detection only, detection plus the 3D model,
 * and the 3D model alone (`detect_defects` off). The last one is why this is a
 * keyed lookup and not a ternary - a screen promising YOLO per frame for a
 * project that will never load the detector reads as a broken pipeline.
 */
const helpKey = computed(() => {
  if (!wizard.detectDefects) return 'inspector.wizard.step3.helpNoDetection'
  return wizard.needs3dModel
    ? 'inspector.wizard.step3.help3d'
    : 'inspector.wizard.step3.help'
})

const counters = computed(() =>
  IMAGE_STATUS_ORDER.map((status) => ({
    status,
    label: t(STATUS_META[status].labelKey),
    count: stats.value?.[status] ?? 0,
    tile: STATUS_META[status].tile,
    dot: STATUS_META[status].dot,
  })),
)

// ------------------------------------------------------------------- polling
async function refresh(): Promise<void> {
  const id = projectId.value
  if (id === null || inFlight) return

  inFlight = true
  controller = new AbortController()

  try {
    const counts = await getProjectImageStats(id, controller.signal)
    // A 3D project's build state lives on the project row, not in the counters.
    if (wizard.needs3dModel) wizard.remember(await getProject(id, controller.signal))

    const signature = JSON.stringify(counts)
    unchangedPolls = signature === previousSignature ? unchangedPolls + 1 : 0
    previousSignature = signature

    stats.value = counts
    lastUpdated.value = new Date()
    pollError.value = null

    reportedFailure = false
    if (model3dState.value === 'waiting') model3dWaitPolls.value += 1
    if (isDone.value || (isPaused.value && counts.processing === 0)) stopPolling()
  } catch (cause) {
    if (cause instanceof DOMException && cause.name === 'AbortError') return
    pollError.value = describeApiError(cause)
    // Keep the interval running: the screen has no manual refresh button any
    // more, and one failed request must not leave it stale forever. What is
    // reported is the *outage*, not the attempt - the inline error stays on
    // screen for as long as it lasts.
    if (!reportedFailure) {
      reportedFailure = true
      toast.error(t('inspector.wizard.step3.toast.pollFailed'), pollError.value)
    }
  } finally {
    inFlight = false
    controller = null
  }
}

/**
 * Fetch immediately and resume the interval.
 *
 * Called by the two things that know the state has just changed: the tab
 * becoming visible again, and a resume the server has accepted. There is no
 * button for it - the timer covers the ordinary case.
 */
async function refreshNow(): Promise<void> {
  await refresh()
  if (!isDone.value) startPolling()
}

function startPolling(): void {
  // A stopped project whose worker has released its frames has nothing to
  // report until it is resumed, so the timer stays off; `refreshNow` is what
  // wakes the screen up again. While frames are still `processing` after a
  // stop, it keeps running so the counters settle on the real numbers.
  if (timer.value !== null) return
  if (isPaused.value && (stats.value?.processing ?? 0) === 0) return
  timer.value = window.setInterval(() => void refresh(), POLL_MS)
}

function stopPolling(): void {
  if (timer.value === null) return
  window.clearInterval(timer.value)
  timer.value = null
}

/** Do not poll a tab nobody is looking at; refresh the moment it comes back. */
function onVisibilityChange(): void {
  if (document.visibilityState === 'hidden') {
    stopPolling()
  } else if (!isDone.value) {
    void refreshNow()
  }
}

// ------------------------------------------------------------ pipeline control
/**
 * Stop the analysis.
 *
 * Fire-and-return: the API raises a flag and the worker notices it between
 * frames, so the frame in flight always finishes and the counters can keep
 * moving for a few seconds after this resolves. The screen says that out loud
 * rather than claiming the batch stopped at the instant of the click.
 */
async function stopProcessing(): Promise<void> {
  const id = projectId.value
  if (id === null || busyAction.value !== null) return

  busyAction.value = 'stop'
  try {
    // The response is the updated project, so the paused state comes from the
    // server rather than from an optimistic local flip.
    wizard.remember(await stopProjectProcessing(id))
    // Not stopped here: the worker finishes its current chunk and hands the
    // rest back over the next seconds, and the counters should show that.
    await refreshNow()
    toast.info(
      t('inspector.wizard.step3.toast.stopRequested'),
      t('inspector.wizard.step3.toast.stopBody'),
    )
  } catch (cause) {
    toast.error(t('inspector.wizard.step3.toast.stopFailed'), describeApiError(cause))
  } finally {
    busyAction.value = null
  }
}

/**
 * Queue frames that were stored but never queued (the upload's own start call
 * failed, or the tab was closed in between). The same call as Resume; offered
 * here so the user does not have to walk back to step 2 for one button.
 */
async function startUnqueued(): Promise<void> {
  await resumeProcessing()
}

/**
 * Resume: clear the stop flag and queue whatever is still pending.
 *
 * Deliberately the same call the wizard makes after an upload - one endpoint
 * queues work, so there is exactly one place that has to clear the flag first.
 */
async function resumeProcessing(): Promise<void> {
  const id = projectId.value
  if (id === null || busyAction.value !== null) return

  busyAction.value = 'resume'
  try {
    const started = await startProjectProcessing(id)
    if (started.task_id !== null) wizard.markQueued(started.task_id)
    // Re-read the project: `processing_stopped_at` is what the paused state and
    // this button are drawn from, and only the server can confirm it is clear.
    await wizard.loadProject(id, { force: true })
    await refreshNow()
    toast.success(
      t('inspector.wizard.step3.toast.resumed'),
      t('inspector.wizard.step3.toast.resumedBody', started.pending_images),
    )
  } catch (cause) {
    toast.error(t('inspector.wizard.step3.toast.resumeFailed'), describeApiError(cause))
  } finally {
    busyAction.value = null
  }
}

/**
 * Analyse the failed frames again. The server re-queues them without
 * rebuilding the 3D model; the counters then move through the usual polling.
 */
async function retryFailed(): Promise<void> {
  const id = projectId.value
  if (id === null || busyAction.value !== null) return

  busyAction.value = 'retry'
  try {
    const result = await retryFailedFrames(id)
    if (result.task_id === null) {
      toast.info(t('inspector.retryFailed.nothing'))
    } else {
      toast.success(
        t('inspector.retryFailed.started'),
        t('inspector.retryFailed.startedBody', result.retried_images),
      )
    }
    await refreshNow()
  } catch (cause) {
    toast.error(
      t('inspector.retryFailed.failed'),
      cause instanceof ApiError && cause.status === 409
        ? t('inspector.retryFailed.busy')
        : describeApiError(cause),
    )
  } finally {
    busyAction.value = null
  }
}

onMounted(async () => {
  const id = projectId.value
  if (id !== null) await wizard.loadProject(id)

  await refresh()
  if (!isDone.value) startPolling()
  document.addEventListener('visibilitychange', onVisibilityChange)
})

onUnmounted(() => {
  stopPolling()
  document.removeEventListener('visibilitychange', onVisibilityChange)
  controller?.abort()
})
</script>

<template>
  <div class="space-y-5">
    <div
      v-if="loadFailed"
      role="alert"
      class="rounded-2xl border border-red-200 bg-red-50 p-6 text-sm text-red-800"
    >
      <div class="flex items-start gap-2.5">
        <AppIcon name="alert" class="mt-0.5 h-5 w-5 shrink-0" />
        <div>
          <p class="font-semibold">{{ t('inspector.wizard.projectUnavailable.title') }}</p>
          <p class="mt-1">{{ wizard.error }}</p>
          <RouterLink
            :to="{ name: ROUTE_NAMES.dashboard }"
            class="mt-3 inline-flex items-center gap-2 rounded-lg border border-red-300 px-3 py-2 font-medium transition hover:bg-red-100"
          >
            <AppIcon name="grid" class="h-4 w-4" />
            {{ t('inspector.wizard.projectUnavailable.back') }}
          </RouterLink>
        </div>
      </div>
    </div>

    <template v-else>
      <!--
        Demo mode: some frames' defects were fabricated because the model
        weights were not loaded. Red and first, because every number below is
        then not a measurement.
      -->
      <div
        v-if="syntheticFrames > 0"
        role="alert"
        class="rounded-xl border border-red-300 bg-red-50 p-4 text-sm text-red-800"
      >
        <div class="flex items-start gap-2.5">
          <AppIcon name="alert" class="mt-0.5 h-5 w-5 shrink-0 text-red-600" />
          <div>
            <p class="font-semibold">{{ t('inspector.wizard.step3.demo.title') }}</p>
            <p class="mt-1">{{ t('inspector.wizard.step3.demo.body', syntheticFrames) }}</p>
          </div>
        </div>
      </div>

      <!-- Stored but never queued: worth saying before the user waits on a bar. -->
      <div
        v-if="unqueuedFrames"
        class="rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm text-amber-900"
      >
        <div class="flex items-start gap-2.5">
          <AppIcon name="alert" class="mt-0.5 h-5 w-5 shrink-0 text-amber-600" />
          <div>
            <p class="font-semibold">
              {{ t('inspector.wizard.step3.unqueued.title', wizard.storedFrames) }}
            </p>
            <p class="mt-1">{{ t('inspector.wizard.step3.unqueued.hint') }}</p>
            <p class="mt-1">{{ t('inspector.wizard.step3.unqueued.hintAction') }}</p>
            <button
              type="button"
              :disabled="busyAction !== null"
              class="mt-3 inline-flex items-center gap-2 rounded-lg bg-amber-600 px-3 py-2 text-sm font-semibold text-white transition hover:bg-amber-700 disabled:cursor-not-allowed disabled:opacity-60"
              @click="startUnqueued"
            >
              <AppIcon name="play" class="h-4 w-4" />
              {{ t('inspector.wizard.step2.actions.start') }}
            </button>
          </div>
        </div>
      </div>

      <!--
        Stopped by the user. Explains three things a bare badge cannot: who did
        it, what is still waiting, and that nothing was thrown away - all of
        which are the questions this state raises.
      -->
      <div
        v-if="isPaused"
        class="rounded-xl border border-violet-200 bg-violet-50 p-4 text-sm text-violet-900"
      >
        <div class="flex items-start gap-2.5">
          <AppIcon name="pause" class="mt-0.5 h-5 w-5 shrink-0 text-violet-600" />
          <div>
            <p class="font-semibold">{{ t('inspector.wizard.step3.paused.title') }}</p>
            <p class="mt-1">
              {{
                remaining > 0
                  ? t('inspector.wizard.step3.paused.remaining', remaining)
                  : t('inspector.wizard.step3.paused.everyFrame')
              }}
              {{ t('inspector.wizard.step3.paused.kept') }}
            </p>
          </div>
        </div>
      </div>

      <section class="rounded-2xl border border-slate-200 bg-white p-6 shadow-sm sm:p-8">
        <div class="flex flex-wrap items-start justify-between gap-4">
          <div class="min-w-0">
            <h2 class="text-lg font-semibold text-slate-900">
              {{ t('inspector.wizard.step3.title') }}
            </h2>
            <p class="mt-1 text-sm text-slate-500">{{ t(helpKey) }}</p>
          </div>
          <span
            v-if="!wizard.detectDefects"
            class="inline-flex items-center gap-1.5 rounded-full bg-amber-50 px-2.5 py-1 text-xs font-medium text-amber-700 ring-1 ring-amber-200 ring-inset"
          >
            <AppIcon name="eyeOff" class="h-3.5 w-3.5" />
            {{ t('inspector.wizard.step3.modeNoDetection') }}
          </span>
          <span
            v-else-if="wizard.needs3dModel"
            class="inline-flex items-center gap-1.5 rounded-full bg-blue-50 px-2.5 py-1 text-xs font-medium text-blue-700 ring-1 ring-blue-200 ring-inset"
          >
            <AppIcon name="cube" class="h-3.5 w-3.5" />
            {{ t('inspector.wizard.step3.mode3d') }}
          </span>
          <span
            v-else
            class="inline-flex items-center gap-1.5 rounded-full bg-slate-100 px-2.5 py-1 text-xs font-medium text-slate-600 ring-1 ring-slate-200 ring-inset"
          >
            <AppIcon name="grid" class="h-3.5 w-3.5" />
            {{ t('inspector.wizard.step3.mode2d') }}
          </span>
        </div>

        <!-- Empty project: nothing is coming, so say so instead of polling forever. -->
        <div
          v-if="stats !== null && total === 0"
          class="mt-6 flex flex-col items-center gap-3 rounded-xl border border-dashed border-slate-300 bg-slate-50 px-6 py-10 text-center"
        >
          <span class="inline-flex h-11 w-11 items-center justify-center rounded-full bg-white ring-1 ring-slate-200">
            <AppIcon name="image" class="h-5 w-5 text-slate-400" />
          </span>
          <div>
            <p class="font-semibold text-slate-900">
              {{ t('inspector.wizard.step3.empty.title') }}
            </p>
            <p class="mt-1 text-sm text-slate-500">
              {{ t('inspector.wizard.step3.empty.body') }}
            </p>
          </div>
          <RouterLink
            :to="{ name: ROUTE_NAMES.projectPhotos, params: { projectId: projectId ?? '' } }"
            class="inline-flex items-center gap-2 rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white transition hover:bg-blue-700"
          >
            <AppIcon name="upload" class="h-4 w-4" />
            {{ t('inspector.wizard.step3.empty.action') }}
          </RouterLink>
        </div>

        <template v-else-if="stats !== null">
          <!-- Progress bar -->
          <div class="mt-6">
            <div class="flex items-end justify-between gap-3">
              <p class="text-sm text-slate-600">
                <span class="text-2xl font-semibold text-slate-900 tabular-nums">{{ percent }}%</span>
                <span class="ml-2">
                  {{ t('inspector.wizard.step3.progress.frames', { processed, total }) }}
                </span>
              </p>
              <p class="text-xs text-slate-500">
                <span v-if="isSettled" class="inline-flex items-center gap-1.5 font-medium text-emerald-700">
                  <AppIcon name="check" class="h-3.5 w-3.5" />
                  {{
                    isDone
                      ? t('inspector.wizard.step3.state.finished')
                      : t('inspector.wizard.step3.state.analysisFinished')
                  }}
                </span>
                <span v-else-if="isPaused" class="inline-flex items-center gap-1.5 font-medium text-violet-700">
                  <AppIcon name="pause" class="h-3.5 w-3.5" />
                  {{ t('inspector.wizard.step3.state.stopped') }}
                </span>
                <!--
                  Reported from the real timer, not from "not settled yet":
                  polling also stops while the tab is hidden, and a screen
                  claiming to refresh every 4 s while doing nothing is worse
                  than saying it is paused. A failed request is deliberately not
                  one of these cases - it keeps retrying (see `refresh`).
                -->
                <span v-else-if="isPolling" class="inline-flex items-center gap-1.5">
                  <AppIcon name="refresh" class="h-3.5 w-3.5 animate-spin text-slate-400" />
                  {{ t('inspector.wizard.step3.state.refreshing', { seconds: POLL_MS / 1000 }) }}
                </span>
                <span v-else class="inline-flex items-center gap-1.5 font-medium text-amber-700">
                  <AppIcon name="clock" class="h-3.5 w-3.5" />
                  {{ t('inspector.wizard.step3.state.paused') }}
                </span>
              </p>
            </div>

            <div
              class="mt-3 h-3 w-full overflow-hidden rounded-full bg-slate-100 ring-1 ring-slate-200 ring-inset"
              role="progressbar"
              :aria-valuenow="percent"
              aria-valuemin="0"
              aria-valuemax="100"
              :aria-label="t('inspector.wizard.step3.progress.frames', { processed, total })"
            >
              <div class="flex h-full w-full">
                <div
                  v-if="stats.failed > 0"
                  class="h-full bg-status-failed transition-all duration-500"
                  :style="{ width: `${(stats.failed / total) * 100}%` }"
                />
                <div
                  class="h-full bg-status-completed transition-all duration-500"
                  :style="{ width: `${(stats.completed / total) * 100}%` }"
                />
              </div>
            </div>

            <div class="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-slate-500">
              <span v-if="lastUpdated">
                {{ t('inspector.wizard.step3.progress.updatedAt', { time: formatTime(lastUpdated) }) }}
              </span>
              <span v-if="pollError" class="font-medium text-red-600">{{ pollError }}</span>
              <!--
                No "Refresh now" button: this screen polls on its own, retries a
                failed request on the next tick, and refreshes the moment the tab
                becomes visible again - a button that only duplicated the timer
                was one more thing on screen for the user to wonder about.
              -->
            </div>
          </div>

          <!-- Counters -->
          <dl class="mt-6 grid grid-cols-2 gap-3 sm:grid-cols-4">
            <div
              v-for="counter in counters"
              :key="counter.status"
              class="rounded-xl border p-4"
              :class="counter.tile"
            >
              <!-- Smaller and wrapping below `sm`: in the two-column phone grid
                   "ПРОАНАЛІЗОВАНО" was wider than its tile and squeezed the dot. -->
              <dt
                class="flex items-center gap-1.5 text-[11px] font-medium tracking-wide break-words text-slate-600 uppercase sm:gap-2 sm:text-xs"
              >
                <span class="h-2 w-2 shrink-0 rounded-full" :class="counter.dot" />
                {{ counter.label }}
              </dt>
              <dd class="mt-2 text-2xl font-semibold text-slate-900 tabular-nums">{{ counter.count }}</dd>
            </div>
          </dl>

          <!-- The 3D reconstruction, as its own stage after the frames. -->
          <div
            v-if="model3dState"
            class="mt-4 flex flex-wrap items-center gap-x-3 gap-y-2 rounded-xl border p-4 text-sm"
            :class="
              model3dState === 'ready'
                ? 'border-emerald-200 bg-emerald-50/60'
                : model3dState === 'failed'
                  ? 'border-red-200 bg-red-50/60'
                  : 'border-blue-200 bg-blue-50/60'
            "
          >
            <AppIcon name="cube" class="h-4 w-4 shrink-0 text-slate-500" />
            <p class="min-w-0 flex-1 text-slate-800">
              <span class="font-medium">{{ t('inspector.wizard.step3.model3d.label') }}:</span>
              {{ model3dLabel }}
            </p>
            <RouterLink
              v-if="model3dState === 'ready' || model3dState === 'failed' || model3dState === 'notStarted'"
              :to="{ name: ROUTE_NAMES.projectModel3d, params: { projectId: projectId ?? '' } }"
              class="shrink-0 text-sm font-medium text-blue-700 hover:underline"
            >
              {{ t('inspector.wizard.step3.model3d.open') }}
            </RouterLink>
            <div
              v-if="model3dState === 'building'"
              class="h-1.5 w-full overflow-hidden rounded-full bg-blue-100"
              aria-hidden="true"
            >
              <div
                class="h-full rounded-full bg-blue-500 transition-all duration-500"
                :style="{ width: `${wizard.project?.model3d_progress ?? 0}%` }"
              />
            </div>
          </div>

          <!-- Failure note -->
          <div
            v-if="hasFailures"
            class="mt-4 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between"
          >
            <p class="text-sm text-red-700">
              {{ t('inspector.wizard.step3.failures.lead', stats.failed) }}
              {{ t('inspector.wizard.step3.failures.hint') }}
            </p>
            <button
              type="button"
              class="inline-flex shrink-0 items-center justify-center gap-2 rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600 disabled:cursor-not-allowed disabled:opacity-60"
              :disabled="busyAction !== null || (stats?.processing ?? 0) > 0"
              @click="retryFailed"
            >
              <span
                v-if="busyAction === 'retry'"
                class="h-4 w-4 animate-spin rounded-full border-2 border-slate-300 border-t-slate-600"
                aria-hidden="true"
              />
              <AppIcon v-else name="refresh" class="h-4 w-4" />
              {{ t('inspector.retryFailed.button') }}
            </button>
          </div>

          <!-- Worker hint -->
          <p v-if="stalledHint" class="mt-4 rounded-lg border border-slate-200 bg-slate-50 p-3 text-sm text-slate-600">
            {{
              t('inspector.wizard.step3.stalled.text', {
                seconds: (UNCHANGED_POLLS_BEFORE_HINT * POLL_MS) / 1000,
              })
            }}
          </p>

        </template>

        <!-- First poll still in flight. -->
        <p v-else class="mt-6 flex items-center gap-2 text-sm text-slate-500" role="status">
          <span class="h-4 w-4 animate-spin rounded-full border-2 border-slate-200 border-t-slate-500" aria-hidden="true" />
          {{ t('inspector.wizard.step3.reading') }}
        </p>

        <!--
          Actions.

          No "upload more frames" link here on purpose: adding photos is the
          second step of the stepper, and the user reaches it by clicking it -
          one route back to the upload screen instead of two.
        -->
        <div class="mt-7 flex flex-wrap items-center justify-end gap-3 border-t border-slate-100 pt-5">
          <div class="flex flex-wrap items-center gap-2">
            <!--
              Stop is offered only while there is something to interrupt, and is
              a *secondary* action: the destructive-looking button next to the
              primary "go and review the results" one would be the wrong default.
            -->
            <button
              v-if="canStop"
              type="button"
              :disabled="busyAction !== null"
              class="inline-flex items-center justify-center gap-2 rounded-lg border border-amber-300 bg-amber-50 px-4 py-2.5 text-sm font-semibold text-amber-800 transition hover:bg-amber-100 disabled:cursor-not-allowed disabled:opacity-60"
              @click="stopProcessing"
            >
              <span
                v-if="busyAction === 'stop'"
                class="h-4 w-4 animate-spin rounded-full border-2 border-amber-300 border-t-amber-700"
                aria-hidden="true"
              />
              <AppIcon v-else name="pause" class="h-4 w-4" />
              {{
                busyAction === 'stop'
                  ? t('inspector.wizard.step3.actions.stopping')
                  : t('inspector.wizard.step3.actions.stop')
              }}
            </button>

            <button
              v-if="canResume"
              type="button"
              :disabled="busyAction !== null"
              class="inline-flex items-center justify-center gap-2 rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white shadow-sm transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-60"
              @click="resumeProcessing"
            >
              <span
                v-if="busyAction === 'resume'"
                class="h-4 w-4 animate-spin rounded-full border-2 border-white/40 border-t-white"
                aria-hidden="true"
              />
              <AppIcon v-else name="play" class="h-4 w-4" />
              {{
                busyAction === 'resume'
                  ? t('inspector.wizard.step3.actions.resuming')
                  : t('inspector.wizard.step3.actions.resume', { n: remaining })
              }}
            </button>

            <RouterLink
              v-if="isSettled && total > 0"
              :to="{ name: ROUTE_NAMES.projectWorkspace, params: { projectId: projectId ?? '' } }"
              class="inline-flex items-center justify-center gap-2 rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white shadow-sm transition hover:bg-blue-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600"
            >
              <AppIcon name="cube" class="h-4 w-4" />
              {{ t('inspector.wizard.step3.actions.workspace') }}
              <AppIcon name="arrowRight" class="h-4 w-4" />
            </RouterLink>

            <button
              v-else-if="!canStop && !canResume"
              type="button"
              disabled
              class="inline-flex cursor-not-allowed items-center justify-center gap-2 rounded-lg bg-slate-200 px-4 py-2.5 text-sm font-semibold text-slate-500"
              :title="t('inspector.wizard.step3.actions.waitingHint')"
            >
              <AppIcon name="clock" class="h-4 w-4" />
              {{ t('inspector.wizard.step3.actions.waiting') }}
            </button>
          </div>
        </div>
      </section>
    </template>
  </div>
</template>
