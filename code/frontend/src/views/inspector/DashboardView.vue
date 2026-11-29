<script setup lang="ts">
/**
 * Inspector dashboard: the project grid and the entry point into the wizard.
 *
 * Data comes from `GET /projects` (newest first). The counters on each card -
 * photos, defects and the status badge - are rolled up server-side into the
 * same response (`Project.stats` / `Project.status`), so rendering the grid
 * costs exactly one request however many projects it shows. Nothing here is
 * derived by asking the API per card.
 *
 * Cover photos are the one exception, and for a different reason: the API
 * stores an object *key*, never a URL, because presigned URLs expire. Each card
 * that has a cover - or, failing that, at least one frame - asks for a fresh
 * signed URL with `fallback`, so a project nobody gave a cover to shows its
 * first frame. Only a project with neither (a draft, or a 404) renders the
 * generated placeholder facade - so the grid is complete even before the first
 * upload. The
 * project's name is drawn on top of either of them, once and in one place,
 * which is what keeps a card with a real photo from being the unnamed one.
 *
 * Every string on the screen comes from the catalogues, and the Ukrainian
 * catalogue is why the counts go through `t()` with a number rather than string
 * interpolation: `3 дефекти` and `34 дефектів` are different words, and only
 * the catalogue knows which form a given count takes.
 *
 * ## A card opens the screen the project is actually at
 *
 * `destinationFor()` reads the same `status` the badge is drawn from. A project
 * mid-analysis - or one the user stopped - opens the *progress* screen, not the
 * workspace: the workspace is about results that do not exist yet, and it used to
 * make the live counters, the only place that says how far the batch has got,
 * unreachable except by hand-editing the URL. A stopped project in particular
 * opens there because that is where "Resume" lives. A draft opens the upload
 * step, which is the next thing that project needs; only a finished project
 * opens the workspace. The workspace keeps a link back to the progress screen,
 * so nothing becomes one-way.
 *
 * ## Editing is a dialog over the grid, like deleting
 *
 * The Edit button sits next to Delete on the card, as a sibling of the link for
 * the same reason: it opens `ProjectEditDialog`, which PATCHes the text fields
 * and then uploads a new cover. The card is replaced with the project the
 * server echoes back, so the grid never shows a name the API has not accepted.
 *
 * ## Deleting is a two-step action on the card itself
 *
 * The button is a *sibling* of the card's link, never a child of it: a
 * `<button>` inside an `<a>` is invalid HTML and would navigate as well as
 * delete. It opens a confirmation dialog rather than deleting on the spot,
 * because the API call takes the frames, the defects and the 3D mapping with it
 * and there is no undo.
 */

import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink, useRouter } from 'vue-router'
import type { RouteLocationRaw } from 'vue-router'

import { ApiError, describeApiError } from '@/api/client'
import {
  deleteProject,
  getProject,
  getProjectMainPhotoUrl,
  listProjects,
  retryFailedFrames,
} from '@/api/projects'
import AppIcon from '@/components/AppIcon.vue'
import ProjectEditDialog from '@/components/ProjectEditDialog.vue'
import { useToasts } from '@/composables/useToasts'
import { dateLocaleFor } from '@/i18n'
import { ROUTE_NAMES } from '@/router/routes/names'
import { useAuthStore } from '@/stores/auth'
import { useWizardStore } from '@/stores/wizard'
import { PROJECT_STATUSES } from '@/types/api'
import type { Project } from '@/types/api'
import { projectDefectCount } from '@/utils/defects'
import { formatDate } from '@/utils/format'
import { projectStatusStyle } from '@/utils/projectStatus'

/**
 * The defect number a card prints, or `null` while a 3D project waits for its
 * model: the grouping that makes six photos of one crack one defect is produced
 * by the reconstruction, and until then there is nothing truthful to show.
 */
function defectCount(project: Project): number | null {
  return projectDefectCount(project.stats, project.needs_3d_model)
}

/**
 * The review progress line: confirmed objects out of all objects.
 *
 * Always counted in 2D, also for a 3D project: confirmation happens per object
 * on each frame in the workspace, and only confirmed masks are projected onto
 * the mesh and grouped there. So "2 defects on the 3D model" and "10 of 27
 * confirmed" are different units on purpose - the second is the work left.
 * Null when there is nothing to review (no detections, or a 3D-only project).
 */
function reviewProgress(project: Project): { label: string; percent: number } | null {
  const { total_defects: total, verified_defects: verified } = project.stats
  if (!project.detect_defects || total === 0) return null
  const key = project.needs_3d_model
    ? 'inspector.dashboard.card.reviewFrames'
    : 'inspector.dashboard.card.review'
  return { label: t(key, { verified, total }), percent: Math.round((verified / total) * 100) }
}

/**
 * The 3D badge: where the reconstruction is, not merely that one was asked for.
 *
 * Read in the order the states override each other: a build in flight wins
 * (it may be replacing an older model or retrying a failure), then the last
 * build's error, then an existing mesh. Null for a project that neither wants
 * a model nor has one.
 */
function model3dBadge(project: Project): { label: string; tone: string; title?: string } | null {
  const card = 'inspector.dashboard.card.model3d'
  if (project.model3d_requested_at !== null) {
    return {
      label:
        project.model3d_progress === null
          ? t(`${card}.building`)
          : t(`${card}.buildingPercent`, { percent: project.model3d_progress }),
      tone: 'bg-blue-600/85 text-white',
    }
  }
  if (project.model3d_error !== null) {
    return { label: t(`${card}.failed`), tone: 'bg-red-600/85 text-white', title: project.model3d_error }
  }
  if (project.stats.has_model3d) {
    return { label: t(`${card}.ready`), tone: 'bg-emerald-600/85 text-white' }
  }
  if (project.needs_3d_model) {
    return { label: t(`${card}.none`), tone: 'bg-slate-900/70 text-white' }
  }
  return null
}

/**
 * One page of projects.
 *
 * Bounded on purpose rather than following the pagination to the end: an Admin
 * sees every project on the installation, and a dashboard that silently issues
 * fifty requests is worse than a grid that says what it is showing.
 */
const PAGE_SIZE = 100

const auth = useAuthStore()
const wizard = useWizardStore()
const router = useRouter()
const toast = useToasts()
const { t, locale } = useI18n()

const projects = ref<Project[]>([])
const total = ref(0)
const loading = ref(true)
const error = ref<string | null>(null)
/** Project id -> signed cover URL, for the cards that actually have a cover. */
const covers = ref<Record<string, string>>({})
/** The project an edit dialog is open for, if any. */
const editingProject = ref<Project | null>(null)
/** The project a confirmation dialog is open for, if any. */
const pendingDelete = ref<Project | null>(null)
/** Whether the shooting-rules dialog is open (shown before the wizard). */
const showRules = ref(false)
/** Project id whose DELETE request is in flight. */
const deletingId = ref<string | null>(null)
const cancelButton = ref<HTMLButtonElement | null>(null)
const rulesDialog = ref<HTMLElement | null>(null)
const rulesContinueButton = ref<HTMLButtonElement | null>(null)
/** What had focus before the rules opened, to give it back on Cancel. */
let rulesOpener: HTMLElement | null = null

const stats = computed(() => ({
  total: total.value,
  needs3d: projects.value.filter((project) => project.needs_3d_model).length,
  // Everything the worker has not finished with, which is what the header
  // summarises: frames queued or in flight.
  inProgress: projects.value.filter(
    (project) => project.status === PROJECT_STATUSES.PROCESSING || project.status === PROJECT_STATUSES.UPLOADING,
  ).length,
}))

const hasMore = computed(() => projects.value.length < total.value)

onMounted(load)

async function load(): Promise<void> {
  loading.value = true
  error.value = null
  try {
    const page = await listProjects({ limit: PAGE_SIZE })
    projects.value = page.items
    total.value = page.total
    // Not awaited: the cards render immediately and fill in their covers when
    // the signed URLs arrive.
    void loadCovers(page.items)
  } catch (cause) {
    error.value = describeApiError(cause)
  } finally {
    loading.value = false
  }
}

/**
 * Fetch the signed cover URL for every project that has one.
 *
 * `allSettled`, not `all`: one unreachable object must not blank out the covers
 * of the other projects. A project that fails here (or has no cover) simply
 * keeps its generated placeholder.
 */
async function loadCovers(items: Project[]): Promise<void> {
  const withCover = items.filter(hasCoverSource)
  const results = await Promise.allSettled(
    withCover.map((project) => getProjectMainPhotoUrl(project.id, { fallback: true })),
  )

  const resolved: Record<string, string> = {}
  for (const [index, result] of results.entries()) {
    const project = withCover[index]
    if (project && result.status === 'fulfilled') resolved[project.id] = result.value.url
  }
  covers.value = resolved
}

/** An uploaded cover, or a frame the API can stand in with. */
function hasCoverSource(project: Project): boolean {
  return project.main_photo_s3_path !== null || project.stats.total_images > 0
}

/** Signed cover (or first frame) when there is one, generated facade otherwise. */
function coverFor(project: Project): string {
  return covers.value[project.id] ?? placeholderPhoto(project.name)
}

/** Opens the shooting rules first; the wizard is entered from `startProject`. */
function createProject(): void {
  rulesOpener = document.activeElement instanceof HTMLElement ? document.activeElement : null
  showRules.value = true
}

/**
 * Focus "Continue" when the rules open.
 *
 * Unlike the delete dialog, the primary action is the safe one here - it only
 * moves on to the wizard - so it takes focus, and Enter (a native click on the
 * focused button) proceeds the way the button does. Focus inside the dialog is
 * also what lets Escape reach its keydown handler at all: before, focus stayed
 * on the button behind the backdrop and Escape did nothing.
 */
watch(showRules, (open) => {
  if (open) void nextTick(() => rulesContinueButton.value?.focus())
})

function closeRules(): void {
  showRules.value = false
  rulesOpener?.focus()
  rulesOpener = null
}

/**
 * Keep Tab inside the open dialog (a modal must not let focus wander onto the
 * page it covers): from the last control Tab wraps to the first, and Shift+Tab
 * the other way round.
 */
function trapRulesFocus(event: KeyboardEvent): void {
  if (event.key !== 'Tab' || rulesDialog.value === null) return
  const focusable = [...rulesDialog.value.querySelectorAll<HTMLElement>('button:not([disabled])')]
  const first = focusable[0]
  const last = focusable[focusable.length - 1]
  if (first === undefined || last === undefined) return
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault()
    last.focus()
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault()
    first.focus()
  }
}

function startProject(): void {
  showRules.value = false
  rulesOpener = null
  // A new project means a fresh wizard: drop the one left open earlier so the
  // step 1 banner does not offer to continue it.
  wizard.clear()
  // Named route, not a literal: the wizard's step 1 lives at `/projects/new`
  // (see `router/routes/inspector.ts`), which is what the URL says today.
  void router.push({ name: ROUTE_NAMES.projectNew })
}

// --------------------------------------------------------------- editing
function askEdit(project: Project): void {
  editingProject.value = project
}

/**
 * Adopt what the API saved: replace the card's copy and re-sign its cover.
 *
 * The cover is fetched again whenever the row still points at one, because the
 * object key is derived from the file extension and a new photo therefore has
 * a new key - the URL cached for the old one would keep showing the previous
 * cover, or 404 after it is deleted server-side.
 */
async function applySavedProject(saved: Project): Promise<void> {
  projects.value = projects.value.map((item) => (item.id === saved.id ? saved : item))
  // Keep the dialog's input in step with the server too: a cover upload that
  // failed leaves it open, and it must compare against the saved row rather
  // than the one it was opened with.
  if (editingProject.value?.id === saved.id) editingProject.value = saved

  if (!hasCoverSource(saved)) {
    const remaining = { ...covers.value }
    delete remaining[saved.id]
    covers.value = remaining
    return
  }

  // A removed cover is re-signed too: the card then falls back to the frame.
  try {
    const signed = await getProjectMainPhotoUrl(saved.id, { fallback: true })
    covers.value = { ...covers.value, [saved.id]: signed.url }
  } catch {
    // The card falls back to its generated placeholder; nothing else is lost.
  }
}

// --------------------------------------------------- retry failed frames
/** Project id whose retry request is in flight. */
const retryingId = ref<string | null>(null)
/** Projects re-read every few seconds while the retried frames are analysed. */
const watchedIds = new Set<string>()
let watchTimer: number | null = null
const WATCH_MS = 5_000

/**
 * Analyse a project's failed frames again (the server does not rebuild the 3D
 * model for this). The list itself is not polled, so the card re-reads its own
 * project until the run is over: the error counter and the status follow it.
 */
async function retryFailed(project: Project): Promise<void> {
  if (retryingId.value !== null) return
  retryingId.value = project.id
  try {
    const result = await retryFailedFrames(project.id)
    if (result.task_id === null) {
      toast.info(t('inspector.retryFailed.nothing'))
    } else {
      toast.success(
        t('inspector.retryFailed.started'),
        t('inspector.retryFailed.startedBody', result.retried_images),
      )
      watchedIds.add(project.id)
    }
    await refreshWatched([project.id])
    scheduleWatch()
  } catch (cause) {
    toast.error(
      t('inspector.retryFailed.failed'),
      cause instanceof ApiError && cause.status === 409
        ? t('inspector.retryFailed.busy')
        : describeApiError(cause),
    )
  } finally {
    retryingId.value = null
  }
}

/** Replace the cards of these projects with a fresh read; drop finished ones from the watch. */
async function refreshWatched(ids: string[]): Promise<void> {
  const fresh = await Promise.allSettled(ids.map((id) => getProject(id)))
  fresh.forEach((outcome, index) => {
    const id = ids[index] ?? ''
    if (outcome.status !== 'fulfilled') {
      watchedIds.delete(id)
      return
    }
    const saved = outcome.value
    projects.value = projects.value.map((item) => (item.id === saved.id ? saved : item))
    // Re-queued frames read as `uploading` until the worker claims them, then
    // `processing`; either way the run is not over yet.
    const running =
      saved.status === PROJECT_STATUSES.PROCESSING || saved.status === PROJECT_STATUSES.UPLOADING
    if (!running) watchedIds.delete(id)
  })
}

function scheduleWatch(): void {
  if (watchTimer !== null || watchedIds.size === 0) return
  watchTimer = window.setTimeout(async () => {
    watchTimer = null
    await refreshWatched([...watchedIds])
    scheduleWatch()
  }, WATCH_MS)
}

onBeforeUnmount(() => {
  watchedIds.clear()
  if (watchTimer !== null) window.clearTimeout(watchTimer)
  watchTimer = null
})

/** "11.11.2026" (uk) / "11/11/2026" (en): the compact date shown beside the name on the cover. */
function formatNumericDate(value: string): string {
  return new Intl.DateTimeFormat(dateLocaleFor(locale.value), {
    day: '2-digit',
    month: '2-digit',
    year: 'numeric',
  }).format(new Date(value))
}

/** Statuses whose next useful screen is the progress one. */
const LIVE_STATUSES: readonly Project['status'][] = [
  PROJECT_STATUSES.UPLOADING,
  PROJECT_STATUSES.PROCESSING,
  PROJECT_STATUSES.PAUSED,
]

/**
 * Where a card leads, given the state the project is actually in.
 *
 * Deliberately answers with the *progress* route while a batch is in flight -
 * see the module docstring - and with the workspace only once there is something
 * to review. `failed` counts as "review it": the counter breakdown and the
 * failure list on the progress screen stay one click away from the workspace.
 */
function destinationFor(project: Project): RouteLocationRaw {
  const params = { projectId: project.id }

  if (project.status === PROJECT_STATUSES.DRAFT) {
    return { name: ROUTE_NAMES.projectPhotos, params }
  }
  if (LIVE_STATUSES.includes(project.status)) {
    return { name: ROUTE_NAMES.projectProgress, params }
  }
  return { name: ROUTE_NAMES.projectWorkspace, params }
}

/** One-line description of what the card will open, for an accessible label. */
function destinationLabel(project: Project): string {
  if (project.status === PROJECT_STATUSES.DRAFT) {
    return t('inspector.dashboard.card.destination.upload')
  }
  if (project.status === PROJECT_STATUSES.PAUSED) {
    return t('inspector.dashboard.card.destination.resume')
  }
  if (LIVE_STATUSES.includes(project.status)) {
    return t('inspector.dashboard.card.destination.progress')
  }
  return t('inspector.dashboard.card.destination.workspace')
}

// --------------------------------------------------------------- deletion
function askDelete(project: Project): void {
  pendingDelete.value = project
}

function cancelDelete(): void {
  if (deletingId.value !== null) return
  pendingDelete.value = null
}

/**
 * Put focus on Cancel when the dialog opens.
 *
 * On the *cancel* button, not on Delete: the dialog opens from a click on a
 * card, and a stray Enter or Space must not confirm a destructive action.
 */
watch(pendingDelete, (project) => {
  if (project !== null) void nextTick(() => cancelButton.value?.focus())
})

async function confirmDelete(): Promise<void> {
  const project = pendingDelete.value
  if (project === null || deletingId.value !== null) return

  deletingId.value = project.id
  try {
    await deleteProject(project.id)
    projects.value = projects.value.filter((item) => item.id !== project.id)
    // The header counts and the pagination note read both of these, so they have
    // to move with the grid - a card that is gone while the total still counts
    // it is the kind of thing nobody notices until a "showing 3 of 4" line.
    total.value = Math.max(0, total.value - 1)
    const remainingCovers = { ...covers.value }
    delete remainingCovers[project.id]
    covers.value = remainingCovers
    pendingDelete.value = null
    toast.success(
      t('inspector.dashboard.toast.deleted'),
      t('inspector.dashboard.toast.deletedBody', { name: project.name }),
    )
  } catch (cause) {
    // The card stays exactly where it was: nothing was deleted, and a dialog
    // that closes on failure would leave the user believing it was.
    toast.error(t('inspector.dashboard.toast.deleteFailed'), describeApiError(cause))
  } finally {
    deletingId.value = null
  }
}

/**
 * Stand-in for a project that has no cover photo yet.
 *
 * Drawn as an inline SVG data URI: no network request, no stock photo
 * pretending to be somebody's building, and the same project always renders the
 * same picture. The project's name is *not* written into it - the card draws the
 * name over whatever the cover is, so a generated cover and an uploaded photo
 * label themselves the same way - it only decides the hue, so two projects never
 * look alike by accident.
 */
function placeholderPhoto(label: string): string {
  const panes: string[] = []
  for (let row = 0; row < 3; row += 1) {
    for (let column = 0; column < 6; column += 1) {
      const lit = (row + column) % 5 === 0
      panes.push(
        `<rect x='${40 + column * 95}' y='${58 + row * 72}' width='64' height='46' rx='3' fill='rgba(255,255,255,${lit ? 0.26 : 0.1})'/>`,
      )
    }
  }

  // Hue from the name, so two projects never look alike by accident.
  let hash = 0
  for (const character of label) hash = (hash * 31 + character.charCodeAt(0)) % 360

  const svg = [
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 640 360'>",
    "<defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>",
    `<stop offset='0' stop-color='hsl(${hash} 38% 34%)'/>`,
    `<stop offset='1' stop-color='hsl(${(hash + 18) % 360} 34% 16%)'/>`,
    '</linearGradient></defs>',
    "<rect width='640' height='360' fill='url(#g)'/>",
    panes.join(''),
    '</svg>',
  ].join('')

  return `data:image/svg+xml,${encodeURIComponent(svg)}`
}
</script>

<template>
  <div class="space-y-8">
    <!-- Page header -->
    <div class="flex flex-col gap-5 sm:flex-row sm:items-end sm:justify-between">
      <div>
        <h1 class="text-2xl font-semibold tracking-tight text-slate-900">
          {{ t('inspector.dashboard.welcome') }}{{ auth.user?.first_name ? `, ${auth.user.first_name}` : '' }}
        </h1>
        <p class="mt-1.5 text-sm text-slate-500">
          {{ t('inspector.dashboard.stats.projects', stats.total) }} ·
          {{ t('inspector.dashboard.stats.with3d', { n: stats.needs3d }) }} ·
          {{ t('inspector.dashboard.stats.inProgress', { n: stats.inProgress }) }}
        </p>
      </div>

      <!--
        One call to action at a time. With projects, this is the top-right
        entry point beside the grid; with none, the button lives inside the
        empty state instead, so a new account does not see the same action
        repeated across the header, the page and the empty panel.
      -->
      <button
        v-if="projects.length > 0"
        type="button"
        class="inline-flex shrink-0 items-center justify-center gap-2 rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white shadow-sm transition hover:bg-blue-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600"
        @click="createProject"
      >
        <AppIcon name="plus" class="h-4 w-4" />
        {{ t('inspector.dashboard.createProject') }}
      </button>
    </div>

    <!-- Load failure -->
    <div
      v-if="error"
      class="flex flex-col gap-3 rounded-2xl border border-red-200 bg-red-50 px-5 py-4 sm:flex-row sm:items-center sm:justify-between"
      role="alert"
    >
      <p class="text-sm text-red-800">
        <span class="font-semibold">{{ t('inspector.dashboard.loadError') }}</span> {{ error }}
      </p>
      <button
        type="button"
        class="shrink-0 rounded-lg border border-red-300 bg-white px-3.5 py-2 text-sm font-medium text-red-700 transition hover:bg-red-100"
        @click="load"
      >
        {{ t('common.tryAgain') }}
      </button>
    </div>

    <!-- Loading skeleton: same grid metrics, so the layout does not jump. -->
    <div v-else-if="loading" class="grid gap-6 sm:grid-cols-2 xl:grid-cols-3" aria-busy="true">
      <div
        v-for="index in 3"
        :key="index"
        class="animate-pulse overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm"
      >
        <div class="aspect-video bg-slate-200" />
        <div class="space-y-3 p-5">
          <div class="h-4 w-2/3 rounded bg-slate-200" />
          <div class="h-3 w-1/2 rounded bg-slate-100" />
          <div class="h-3 w-full rounded bg-slate-100" />
        </div>
      </div>
    </div>

    <!-- Project grid -->
    <div v-else-if="projects.length > 0" class="space-y-4">
      <div class="grid gap-6 sm:grid-cols-2 xl:grid-cols-3">
        <div
          v-for="project in projects"
          :key="project.id"
          class="group relative flex flex-col overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm transition hover:-translate-y-0.5 hover:border-blue-300 hover:shadow-md"
        >
          <!--
            The link covers the whole card. It is a *sibling* of the actions
            below, not their parent: a <button> inside an <a> is invalid HTML
            and clicking Delete would open the project as well.
          -->
          <RouterLink
            :to="destinationFor(project)"
            :aria-label="`${project.name} — ${destinationLabel(project)}`"
            :aria-describedby="project.stats.failed_images > 0 ? `failed-tip-${project.id}` : undefined"
            class="group/card flex flex-1 flex-col rounded-2xl focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-blue-600"
          >
            <div class="relative aspect-video overflow-hidden bg-slate-200">
              <img
                :src="coverFor(project)"
                :alt="t('inspector.dashboard.card.coverAlt', { name: project.name })"
                loading="lazy"
                class="h-full w-full object-cover transition duration-300 group-hover:scale-[1.03]"
              />
              <!-- Status and 3D state stacked on the left, so a long 3D label
                   ("3D будується · 45%") never collides with Edit/Delete on
                   the right of a narrow card. -->
              <div class="absolute top-3 left-3 flex flex-col items-start gap-1.5">
                <span
                  class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-medium ring-1 ring-inset"
                  :class="projectStatusStyle(project.status).badge"
                >
                  <span
                    class="h-1.5 w-1.5 rounded-full"
                    :class="projectStatusStyle(project.status).dot"
                  />
                  {{ t(projectStatusStyle(project.status).labelKey) }}
                </span>
                <span
                  v-if="model3dBadge(project)"
                  class="inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-medium backdrop-blur-sm"
                  :class="model3dBadge(project)?.tone"
                  :title="model3dBadge(project)?.title"
                >
                  <AppIcon name="cube" class="h-3.5 w-3.5" />
                  {{ model3dBadge(project)?.label }}
                </span>
              </div>

              <!--
                The name is written *over* the cover, not under it: the photo is
                what a reviewer recognises a project by, and a card whose name
                sits below the fold of its own picture reads as an unnamed photo
                with some metadata under it. The gradient is what keeps the name
                legible on a bright facade.
              -->
              <p
                class="absolute inset-x-0 bottom-0 flex items-baseline gap-3 bg-gradient-to-t from-slate-950/85 via-slate-950/45 to-transparent px-4 pt-10 pb-3 text-sm font-semibold text-white"
              >
                <!-- `min-w-0` lets a long name shrink and truncate with an
                     ellipsis; `shrink-0` keeps the date whole and on the line. -->
                <span class="min-w-0 flex-1 truncate">{{ project.name }}</span>
                <time
                  class="shrink-0 text-xs font-normal whitespace-nowrap text-white/80"
                  :datetime="project.created_at"
                  :title="formatDate(project.created_at, dateLocaleFor(locale))"
                >
                  {{ formatNumericDate(project.created_at) }}
                </time>
              </p>
            </div>

            <div class="flex flex-1 flex-col gap-3 p-4 sm:p-5">
              <!--
                The name is not repeated here: it is written over the cover
                above, and the img `alt` and the link's accessible name carry it
                for anything that cannot see the picture.
              -->
              <p
                v-if="project.location"
                class="flex items-center gap-1.5 text-sm text-slate-500"
              >
                <AppIcon name="mapPin" class="h-4 w-4 shrink-0 text-slate-400" />
                <span class="truncate">{{ project.location }}</span>
              </p>

              <p v-if="project.description" class="line-clamp-2 text-sm text-slate-600">
                {{ project.description }}
              </p>

              <!-- Review progress: the work left on this project, in 2D objects
                   (see `reviewProgress`). -->
              <!-- Label and bar share one line, so the block costs a single row. -->
              <div v-if="reviewProgress(project)" class="mt-auto flex items-center gap-3">
                <p class="text-xs font-medium whitespace-nowrap text-slate-600">{{ reviewProgress(project)?.label }}</p>
                <div class="h-1.5 min-w-10 flex-1 overflow-hidden rounded-full bg-slate-100" aria-hidden="true">
                  <div
                    class="h-full rounded-full"
                    :class="reviewProgress(project)?.percent === 100 ? 'bg-emerald-500' : 'bg-blue-500'"
                    :style="{ width: `${reviewProgress(project)?.percent ?? 0}%` }"
                  />
                </div>
              </div>

              <!--
                All counters on one line: photos, defects, errors (the date sits
                on the cover, next to the name). To fit a phone-width card the
                icons are dropped below `sm` and the gaps tighten.
                `flex-wrap` + `whitespace-nowrap` per item stay as the safety
                net: if a translation is ever too long, a counter moves to the
                next line whole instead of breaking inside itself ("395 / фото").
              -->
              <div
                class="relative flex flex-wrap items-center gap-x-2 gap-y-1.5 border-t border-slate-100 pt-3 text-xs text-slate-500 sm:gap-x-4"
                :class="reviewProgress(project) ? '' : 'mt-auto'"
              >
                <span class="inline-flex items-center gap-1.5 whitespace-nowrap">
                  <AppIcon name="image" class="hidden h-4 w-4 text-slate-400 sm:block" />
                  {{ t('inspector.counts.photos', project.stats.total_images) }}
                </span>
                <span
                  v-if="defectCount(project) !== null"
                  class="inline-flex items-center gap-1.5 whitespace-nowrap"
                >
                  <AppIcon name="alert" class="hidden h-4 w-4 text-slate-400 sm:block" />
                  {{
                    project.needs_3d_model
                      ? t('inspector.dashboard.card.defects3d', defectCount(project) ?? 0)
                      : t('inspector.counts.defects', defectCount(project) ?? 0)
                  }}
                </span>
                <!--
                  Failed frames, with the explanation as a tooltip. The tooltip
                  shows on hover of the counter and also while the card link has
                  keyboard focus (`group-focus-visible/card`), and the link points
                  at it with `aria-describedby`, so a screen reader reads it too.
                  The counter itself is not focusable: it lives inside the card's
                  link, and a focus stop inside a link is invalid HTML. The
                  bubble is positioned against the whole row (the counter is not
                  `relative`), so it spans the card's width and is never cut off
                  by the card's rounded, overflow-hidden edge.
                -->
                <span
                  v-if="project.stats.failed_images > 0"
                  class="group/failed inline-flex items-center gap-1.5 whitespace-nowrap text-red-600"
                >
                  <AppIcon name="alert" class="hidden h-4 w-4 sm:block" />
                  {{ t('inspector.dashboard.card.failed', project.stats.failed_images) }}
                  <span
                    :id="`failed-tip-${project.id}`"
                    role="tooltip"
                    class="pointer-events-none invisible absolute inset-x-0 bottom-full z-10 mb-2 rounded-lg bg-slate-900 px-3 py-2 text-xs leading-snug font-normal whitespace-normal text-white opacity-0 shadow-lg transition group-hover/failed:visible group-hover/failed:opacity-100 group-focus-visible/card:visible group-focus-visible/card:opacity-100"
                  >
                    {{ t('inspector.dashboard.card.failedTitle', project.stats.failed_images) }}
                  </span>
                </span>
              </div>
            </div>
          </RouterLink>

          <!--
            Actions over the cover photo: retry the failed frames (only when
            there are some), Edit and Delete.
          -->
          <div class="absolute top-3 right-3 flex items-center gap-2">
            <button
              v-if="project.stats.failed_images > 0"
              type="button"
              :disabled="retryingId !== null || deletingId === project.id"
              :aria-busy="retryingId === project.id"
              :aria-label="t('inspector.retryFailed.aria', { name: project.name })"
              :title="t('inspector.retryFailed.title', project.stats.failed_images)"
              class="inline-flex h-7 w-7 items-center justify-center rounded-full bg-slate-900/60 text-white backdrop-blur-sm transition hover:bg-blue-600 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-500 disabled:cursor-not-allowed disabled:opacity-60"
              @click="retryFailed(project)"
            >
              <span
                v-if="retryingId === project.id"
                class="h-3.5 w-3.5 animate-spin rounded-full border-2 border-white/40 border-t-white"
                aria-hidden="true"
              />
              <AppIcon v-else name="refresh" class="h-4 w-4" />
            </button>
            <button
              type="button"
              :disabled="deletingId === project.id"
              :aria-label="t('inspector.dashboard.card.edit', { name: project.name })"
              :title="t('inspector.dashboard.card.editTitle', { name: project.name })"
              class="inline-flex h-7 w-7 items-center justify-center rounded-full bg-slate-900/60 text-white backdrop-blur-sm transition hover:bg-blue-600 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-500 disabled:cursor-not-allowed disabled:opacity-60"
              @click="askEdit(project)"
            >
              <AppIcon name="edit" class="h-4 w-4" />
            </button>
            <button
              type="button"
              :disabled="deletingId === project.id"
              :aria-label="t('inspector.dashboard.card.delete', { name: project.name })"
              :title="t('inspector.dashboard.card.deleteTitle', { name: project.name })"
              class="inline-flex h-7 w-7 items-center justify-center rounded-full bg-slate-900/60 text-white backdrop-blur-sm transition hover:bg-red-600 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-red-500 disabled:cursor-not-allowed disabled:opacity-60"
              @click="askDelete(project)"
            >
              <AppIcon name="trash" class="h-4 w-4" />
            </button>
          </div>
        </div>
      </div>

      <p v-if="hasMore" class="text-center text-xs text-slate-500">
        {{ t('inspector.dashboard.more', { shown: projects.length, total }) }}
      </p>
    </div>

    <!-- Empty state -->
    <div
      v-else
      class="flex flex-col items-center gap-4 rounded-2xl border border-dashed border-slate-300 bg-white px-6 py-14 text-center"
    >
      <span class="inline-flex h-12 w-12 items-center justify-center rounded-full bg-slate-100">
        <AppIcon name="cube" class="h-6 w-6 text-slate-400" />
      </span>
      <div>
        <h2 class="text-base font-semibold text-slate-900">{{ t('inspector.dashboard.empty.title') }}</h2>
        <p class="mt-1 text-sm text-slate-500">
          {{ t('inspector.dashboard.empty.body') }}
        </p>
      </div>
      <button
        type="button"
        class="inline-flex items-center gap-2 rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white shadow-sm transition hover:bg-blue-700"
        @click="createProject"
      >
        <AppIcon name="plus" class="h-4 w-4" />
        {{ t('inspector.dashboard.createProject') }}
      </button>
    </div>

    <!--
      Edit dialog.

      Keyed by project id, so swapping which card is being edited mounts a
      fresh dialog instead of leaving the previous project's fields on screen.
    -->
    <ProjectEditDialog
      v-if="editingProject !== null"
      :key="editingProject.id"
      :project="editingProject"
      @close="editingProject = null"
      @saved="applySavedProject"
    />

    <!--
      Shooting rules, shown before the new-project wizard opens.
    -->
    <div
      v-if="showRules"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4"
      @click.self="closeRules"
      @keydown.esc="closeRules"
      @keydown="trapRulesFocus"
    >
      <div
        ref="rulesDialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="shooting-rules-title"
        class="w-full max-w-lg rounded-2xl border border-slate-200 bg-white p-6 shadow-xl"
      >
        <h2 id="shooting-rules-title" class="text-base font-semibold text-slate-900">
          {{ t('inspector.dashboard.rules.title') }}
        </h2>
        <p class="mt-2 text-sm text-slate-600">{{ t('inspector.dashboard.rules.intro') }}</p>
        <ul class="mt-4 list-disc space-y-2 pl-5 text-sm text-slate-700">
          <li>{{ t('inspector.dashboard.rules.items.angle') }}</li>
          <li>{{ t('inspector.dashboard.rules.items.distance') }}</li>
          <li>{{ t('inspector.dashboard.rules.items.frame') }}</li>
          <li>{{ t('inspector.dashboard.rules.items.overlap') }}</li>
          <li>{{ t('inspector.dashboard.rules.items.light') }}</li>
          <li>{{ t('inspector.dashboard.rules.items.model3d') }}</li>
        </ul>

        <div class="mt-6 flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
          <button
            type="button"
            class="rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600"
            @click="closeRules"
          >
            {{ t('common.cancel') }}
          </button>
          <button
            ref="rulesContinueButton"
            type="button"
            class="inline-flex items-center justify-center rounded-lg bg-blue-600 px-4 py-2 text-sm font-semibold text-white shadow-sm transition hover:bg-blue-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600"
            @click="startProject"
          >
            {{ t('inspector.dashboard.rules.continue') }}
          </button>
        </div>
      </div>
    </div>

    <!--
      Delete confirmation.

      A dialog rather than `window.confirm()`: the project's name, its counters
      and the fact that nothing can be recovered are all things the user has to
      be able to read before deciding, and a native confirm cannot be styled,
      cannot show the amber "still processing" note, and blocks the whole tab.
      Escape and a click on the backdrop both mean "cancel".
    -->
    <div
      v-if="pendingDelete"
      class="fixed inset-0 z-50 flex items-center justify-center bg-slate-900/50 p-4"
      @click.self="cancelDelete"
      @keydown.esc="cancelDelete"
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="delete-project-title"
        aria-describedby="delete-project-body"
        class="w-full max-w-md rounded-2xl border border-slate-200 bg-white p-6 shadow-xl"
      >
        <div class="flex items-start gap-3">
          <span
            class="inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-red-100"
          >
            <AppIcon name="trash" class="h-5 w-5 text-red-600" />
          </span>
          <div class="min-w-0">
            <h2 id="delete-project-title" class="text-base font-semibold text-slate-900">
              {{ t('inspector.dashboard.delete.title', { name: pendingDelete.name }) }}
            </h2>
            <p id="delete-project-body" class="mt-1.5 text-sm text-slate-600">
              {{
                t('inspector.dashboard.delete.body', {
                  photos: t('inspector.counts.photos', pendingDelete.stats.total_images),
                  defects: t(
                  'inspector.counts.defects',
                  defectCount(pendingDelete) ?? pendingDelete.stats.total_defects,
                ),
                })
              }}
              <span class="font-medium text-slate-800">{{ t('inspector.dashboard.delete.noUndo') }}</span>
            </p>
            <p
              v-if="
                pendingDelete.status === PROJECT_STATUSES.PROCESSING ||
                pendingDelete.status === PROJECT_STATUSES.UPLOADING
              "
              class="mt-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-sm text-amber-900"
            >
              {{ t('inspector.dashboard.delete.stillRunning') }}
            </p>
          </div>
        </div>

        <div class="mt-6 flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
          <button
            ref="cancelButton"
            type="button"
            class="rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-100 disabled:opacity-50"
            :disabled="deletingId !== null"
            @click="cancelDelete"
          >
            {{ t('common.cancel') }}
          </button>
          <button
            type="button"
            class="inline-flex items-center justify-center gap-2 rounded-lg bg-red-600 px-4 py-2 text-sm font-semibold text-white shadow-sm transition hover:bg-red-700 disabled:cursor-not-allowed disabled:opacity-60"
            :disabled="deletingId !== null"
            @click="confirmDelete"
          >
            <span
              v-if="deletingId !== null"
              class="h-4 w-4 animate-spin rounded-full border-2 border-white/40 border-t-white"
              aria-hidden="true"
            />
            <AppIcon v-else name="trash" class="h-4 w-4" />
            {{ deletingId !== null ? t('inspector.dashboard.delete.deleting') : t('inspector.dashboard.delete.confirm') }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
