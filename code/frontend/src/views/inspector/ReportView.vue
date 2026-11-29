<script setup lang="ts">
/**
 * The inspection report: the printable answer to "what was found, where".
 *
 * **One card per physical defect, not per photo.** The entries come from the
 * project's 3D grouping (`GET /projects/{id}/report`), so six photographs of one
 * crack are one card - the same unit the reconstruction page draws and the same
 * number the project header counts.
 *
 * **Two columns: the photo, then the two things it cannot say.** The left - and
 * by far the larger - column is the frame the server picked as the best view of
 * that defect: the source mask covering the largest share of its picture, which
 * is exactly the photo a click on the 3D mask opens, with the mask drawn on it.
 * The right column stacks the position above the note: where on the building,
 * and what the inspector wants to say about it. Everything else about the
 * damage - its type, confidence, how many photos found it - is in the card's
 * header, so neither column repeats it.
 *
 * **The position is the model, not a diagram.** The reconstructed mesh is shown
 * from the side the damage faces, with a point on the defect
 * (`DefectLocationView`): the question a reader has is "where on that wall",
 * and a building is easier to recognise than a coordinate triple.
 *
 * **The note belongs to the physical defect.** It is stored on the 2D masks, one
 * per photo; this page shows every distinct note the defect's photos carry, and
 * saving here writes one text to all of them (`POST /defects/batch`), so the 2D
 * workspace, the 3D page and the report read the same note - there is no second
 * copy to reconcile.
 *
 * **The PDF is the same document.** `POST /projects/{id}/report.pdf` renders this
 * payload through headless Chromium, so what is downloaded is what is on screen.
 * A printed page cannot run WebGL, so the download carries the stills of the
 * building this page drew, and the PDF prints those.
 *
 * **No model yet is a state, not an error.** The API answers with an empty
 * report (`model_3d_id` null), and the page says the report appears once the 3D
 * model is built - with the project's own header, so the tabs stay reachable.
 */

import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink, useRoute } from 'vue-router'

import { describeApiError } from '@/api/client'
import { applyDefectBatch, downloadProjectReport, getProjectReport } from '@/api/projects'
import AppIcon from '@/components/AppIcon.vue'
import AppSpinner from '@/components/AppSpinner.vue'
import ProjectViewHeader from '@/components/ProjectViewHeader.vue'
import DefectLocationView from '@/components/workspace/DefectLocationView.vue'
import DefectMaskOverlay from '@/components/workspace/DefectMaskOverlay.vue'
import { useToasts } from '@/composables/useToasts'
import { dateLocaleFor } from '@/i18n'
import { ROUTE_NAMES } from '@/router/routes/names'
import { useAuthStore } from '@/stores/auth'
import type { ProjectReport, ReportDefect } from '@/types/api'
import { defectClassStyle, type MaskShape } from '@/utils/defects'
import { releaseLocationModels } from '@/utils/locationModels'

/** Mirrors the API's cap, so the counter and the server agree. */
const COMMENT_MAX = 2000

const route = useRoute()
const auth = useAuthStore()
const toasts = useToasts()
const { t, locale } = useI18n()

const projectId = computed(() => String(route.params.projectId ?? ''))

const report = ref<ProjectReport | null>(null)
const loading = ref(true)
const error = ref<string | null>(null)
const downloading = ref(false)
/** Defect id -> the note as it sits in that card's editor. */
const drafts = ref<Record<string, string>>({})
/** Defect id whose request is in flight. */
const savingId = ref<string | null>(null)
/** Group id -> the still of the building the card drew; sent with the PDF. */
const stills = ref<Record<string, string>>({})

const project = computed(() => report.value?.project ?? null)
/** An Admin may read a project but does not annotate one (the API agrees). */
const canEdit = computed(() => auth.isInspector)

/** Keeps the download button saying something while Chromium works. */
const downloadLabel = computed(() =>
  downloading.value ? t('inspector.report.preparing') : t('inspector.report.download'),
)

/** "27 лист. 2026 р., 13:30": date and time in the browser's own zone. */
function dateTime(value: string): string {
  return new Intl.DateTimeFormat(dateLocaleFor(locale.value), {
    dateStyle: 'medium',
    timeStyle: 'short',
  }).format(new Date(value))
}

function day(value: string): string {
  return new Intl.DateTimeFormat(dateLocaleFor(locale.value), { dateStyle: 'medium' }).format(
    // A bare "2026-08-16" is parsed as UTC midnight; pinning it to noon keeps
    // the same calendar day in every zone.
    new Date(value.length === 10 ? `${value}T12:00:00` : value),
  )
}

const generatedAt = computed(() => (report.value ? dateTime(report.value.generated_at) : '—'))

/** The sortie's day from the frames' EXIF, or the day the project was created. */
const flightDay = computed(() => {
  const loaded = report.value
  if (!loaded) return '—'
  return day(loaded.flight_date ?? loaded.project.created_at)
})

/** The four totals, each one label: "2 дефекти", "395 кадрів". */
const totals = computed(() => {
  const loaded = report.value
  if (!loaded) return []
  return [
    t('inspector.report.summary.total', loaded.total_defects),
    t('inspector.report.summary.crack', loaded.crack_defects),
    t('inspector.report.summary.spalling', loaded.spalling_defects),
    t('inspector.report.summary.frames', loaded.project.stats.total_images),
  ]
})

/** The project has no 3D model yet: the report is waiting for it. */
const noModel = computed(() => report.value !== null && report.value.model_3d_id === null)
const canDownload = computed(() => (report.value?.defects.length ?? 0) > 0)

onMounted(load)
// The mesh behind the stills is the big allocation; the stills stay cached.
onBeforeUnmount(releaseLocationModels)

async function load(): Promise<void> {
  if (!projectId.value) {
    error.value = t('inspector.report.missingId')
    loading.value = false
    return
  }
  loading.value = true
  error.value = null
  try {
    const loaded = await getProjectReport(projectId.value)
    report.value = loaded
    drafts.value = Object.fromEntries(
      loaded.defects.map((defect) => [defect.defect_id, defect.comment ?? '']),
    )
  } catch (cause) {
    error.value = describeApiError(cause)
  } finally {
    loading.value = false
  }
}

/** The mask of one reported defect, drawn with the reviewer's own overlay. */
function shapesFor(defect: ReportDefect): MaskShape[] {
  return [
    {
      rings: defect.mask_polygon ?? [],
      defectClass: defect.defect_class,
      active: true,
      id: defect.defect_id,
    },
  ]
}

/** An entry whose editor holds text the stored row does not. */
function isDirty(defect: ReportDefect): boolean {
  return (drafts.value[defect.defect_id] ?? '').trim() !== (defect.comment ?? '').trim()
}

/**
 * Save one card's note: the physical defect's, so one batch request writes the
 * same text to every mask of it, on every photo (an empty text clears them
 * all). The editor opened with every distinct note the photos carried, one per
 * line, so nothing written on a single photo is lost by saving here.
 */
async function saveComment(defect: ReportDefect): Promise<void> {
  if (!canEdit.value || savingId.value !== null) return
  savingId.value = defect.defect_id
  const value = (drafts.value[defect.defect_id] ?? '').trim() || null
  const ids = defect.source_defect_ids.length ? defect.source_defect_ids : [defect.defect_id]
  try {
    await applyDefectBatch(
      projectId.value,
      ids.map((id) => ({ op: 'update' as const, id, comment: value })),
    )
    defect.comment = value
    drafts.value = { ...drafts.value, [defect.defect_id]: value ?? '' }
    toasts.success(t('inspector.comment.saved'), t('inspector.comment.savedBody'))
  } catch (cause) {
    toasts.error(t('inspector.comment.saveFailed'), describeApiError(cause))
  } finally {
    savingId.value = null
  }
}

/**
 * Download the server-rendered PDF.
 *
 * A `Blob`, not a link: the endpoint is behind the bearer token and Chromium
 * cannot be pointed at a URL that needs an Authorization header. The file is
 * saved under an ASCII name because a Cyrillic one is mangled by plenty of
 * clients, and the server prints the document in the interface's language.
 */
async function download(): Promise<void> {
  if (downloading.value || !canDownload.value) return
  downloading.value = true
  try {
    const lang = locale.value === 'en' ? 'en' : 'uk'
    const blob = await downloadProjectReport(projectId.value, {
      lang,
      // The reader's zone, so the PDF's times are the times on their clock.
      tz: Intl.DateTimeFormat().resolvedOptions().timeZone || 'Europe/Kyiv',
      views: stills.value,
    })
    const name = (project.value?.name ?? 'project')
      .replace(/[^A-Za-z0-9]+/g, '-')
      .replace(/^-+|-+$/g, '')
      .toLowerCase()
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `${lang === 'en' ? 'report' : 'zvit'}-${name || 'project'}.pdf`
    document.body.appendChild(link)
    link.click()
    link.remove()
    URL.revokeObjectURL(url)
  } catch (cause) {
    toasts.error(t('inspector.report.downloadFailed'), describeApiError(cause))
  } finally {
    downloading.value = false
  }
}
</script>

<template>
  <div class="flex min-h-0 flex-1 flex-col bg-slate-100">
    <ProjectViewHeader :project="project" view="report" />

    <!--
      Full width of the workspace column, deliberately not a centred max-w-5xl
      page: the photos are the substance of a report, and a wide screen should
      give them the width instead of empty gutters on both sides.
    -->
    <div class="w-full space-y-6 p-4 sm:p-6">
      <!-- Title and the one action this page owns -->
      <div class="flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h2 class="text-xl font-semibold tracking-tight text-slate-900">
            {{ t('inspector.report.title') }}
          </h2>
          <p v-if="report" class="mt-1 text-xs text-slate-400">
            {{ t('inspector.report.generated', { date: generatedAt }) }}
          </p>
        </div>

        <!-- The title sits on a wrapper: a disabled button shows no tooltip. -->
        <span
          v-if="report"
          class="inline-flex shrink-0"
          :title="canDownload ? undefined : t('inspector.report.downloadEmpty')"
        >
          <button
            type="button"
            class="inline-flex w-full items-center justify-center gap-2 rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white shadow-sm transition hover:bg-blue-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600 disabled:cursor-not-allowed disabled:opacity-60 sm:w-auto"
            :disabled="downloading || !canDownload"
            :aria-describedby="canDownload ? undefined : 'report-download-empty'"
            @click="download"
          >
            <span
              v-if="downloading"
              class="h-4 w-4 animate-spin rounded-full border-2 border-white/40 border-t-white"
              aria-hidden="true"
            />
            <AppIcon v-else name="download" class="h-4 w-4" />
            {{ downloadLabel }}
          </button>
        </span>
        <p v-if="report && !canDownload" id="report-download-empty" class="sr-only">
          {{ t('inspector.report.downloadEmpty') }}
        </p>
      </div>

      <!-- Load failure -->
      <div
        v-if="error"
        class="flex flex-col gap-3 rounded-xl border border-red-200 bg-red-50 px-5 py-4 sm:flex-row sm:items-center sm:justify-between"
        role="alert"
      >
        <p class="text-sm text-red-800">
          <span class="font-semibold">{{ t('inspector.report.loadError') }}</span> {{ error }}
        </p>
        <button
          type="button"
          class="shrink-0 rounded-lg border border-red-300 bg-white px-3.5 py-2 text-sm font-medium text-red-700 transition hover:bg-red-100"
          @click="load"
        >
          {{ t('common.tryAgain') }}
        </button>
      </div>

      <div v-else-if="loading" class="flex flex-col items-center gap-3 py-16 text-slate-500">
        <AppSpinner :label="t('inspector.report.loading')" />
      </div>

      <template v-else-if="report">
        <!-- Who, when and with what: from the owner's profile and the frames. -->
        <dl
          class="grid gap-x-6 gap-y-2 rounded-xl border border-slate-200 bg-white px-4 py-3 text-sm shadow-sm sm:grid-cols-3"
        >
          <div class="min-w-0">
            <dt class="text-xs text-slate-500">{{ t('inspector.report.meta.inspector') }}</dt>
            <dd class="truncate font-medium text-slate-900">
              {{ report.inspector_name ?? '—' }}
            </dd>
          </div>
          <div class="min-w-0">
            <dt class="text-xs text-slate-500">{{ t('inspector.report.meta.flightDate') }}</dt>
            <dd class="font-medium text-slate-900">{{ flightDay }}</dd>
          </div>
          <div class="min-w-0">
            <dt class="text-xs text-slate-500">{{ t('inspector.report.meta.uav') }}</dt>
            <dd v-if="report.uav_type" class="truncate font-medium text-slate-900">
              {{ report.uav_type }}
            </dd>
            <dd v-else class="text-slate-500">
              {{ t('inspector.report.meta.notSpecified') }}
              <RouterLink
                v-if="canEdit"
                :to="{ name: ROUTE_NAMES.profile }"
                class="ml-1 text-xs text-blue-600 underline-offset-2 hover:underline"
              >
                {{ t('inspector.report.meta.uavHint') }}
              </RouterLink>
            </dd>
          </div>
        </dl>

        <!--
          Totals: one label each, number included ("2 ДЕФЕКТИ"). One row of four
          from 640 px up; two by two below, where four in a row would wrap
          "1 ВІДШАРУВАННЯ" letter by letter.
        -->
        <div class="grid grid-cols-2 gap-3 sm:grid-cols-4">
          <div
            v-for="label in totals"
            :key="label"
            class="rounded-xl border border-slate-200 bg-white px-4 py-3 shadow-sm"
          >
            <p class="text-sm font-semibold text-slate-900 uppercase sm:text-lg sm:tracking-wide">
              {{ label }}
            </p>
          </div>
        </div>

        <!-- No 3D model yet: the report is waiting for it, nothing went wrong. -->
        <div
          v-if="noModel"
          class="flex flex-col items-center gap-3 rounded-2xl border border-dashed border-slate-300 bg-white px-6 py-12 text-center"
        >
          <span class="inline-flex h-12 w-12 items-center justify-center rounded-full bg-slate-100">
            <AppIcon name="cube" class="h-6 w-6 text-slate-400" />
          </span>
          <div>
            <h3 class="text-base font-semibold text-slate-900">
              {{ t('inspector.report.noModel.title') }}
            </h3>
            <p class="mx-auto mt-1 max-w-lg text-sm text-slate-500">
              {{ t('inspector.report.noModel.body') }}
            </p>
          </div>
          <RouterLink
            :to="{ name: ROUTE_NAMES.projectModel3d, params: { projectId } }"
            class="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 px-3.5 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-100"
          >
            <AppIcon name="cube" class="h-4 w-4" />
            {{ t('inspector.report.noModel.action') }}
          </RouterLink>
        </div>

        <!-- Nothing mapped yet -->
        <div
          v-else-if="report.defects.length === 0"
          class="flex flex-col items-center gap-3 rounded-2xl border border-dashed border-slate-300 bg-white px-6 py-12 text-center"
        >
          <span class="inline-flex h-12 w-12 items-center justify-center rounded-full bg-slate-100">
            <AppIcon name="report" class="h-6 w-6 text-slate-400" />
          </span>
          <div>
            <h3 class="text-base font-semibold text-slate-900">
              {{ t('inspector.report.empty.title') }}
            </h3>
            <p class="mx-auto mt-1 max-w-lg text-sm text-slate-500">
              {{ t('inspector.report.empty.body') }}
            </p>
          </div>
          <RouterLink
            :to="{ name: ROUTE_NAMES.projectModel3d, params: { projectId } }"
            class="inline-flex items-center gap-1.5 rounded-lg border border-slate-300 px-3.5 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-100"
          >
            <AppIcon name="cube" class="h-4 w-4" />
            {{ t('inspector.report.empty.action') }}
          </RouterLink>
        </div>

        <!-- One card per physical defect -->
        <div v-else class="space-y-4">
          <article
            v-for="(defect, index) in report.defects"
            :key="defect.defect_id"
            class="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm"
          >
            <header
              class="flex flex-wrap items-center gap-x-3 gap-y-1 border-b border-slate-100 px-4 py-3"
            >
              <span class="text-sm font-semibold tabular-nums text-slate-400">
                {{ String(index + 1).padStart(2, '0') }}
              </span>
              <span
                class="inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-xs font-medium ring-1 ring-inset"
                :class="defectClassStyle(defect.defect_class).badge"
              >
                {{ t(defectClassStyle(defect.defect_class).labelKey) }}
              </span>
              <!-- A mask drawn by hand has no model confidence to report. -->
              <span class="text-xs text-slate-500">
                <template v-if="defect.hand_drawn || defect.confidence_score === null">
                  {{ t('inspector.report.entry.handDrawn') }}
                </template>
                <template v-else>
                  {{ t('inspector.report.entry.confidence') }}
                  {{ Math.round(defect.confidence_score * 100) }}%
                </template>
              </span>
              <span class="text-xs text-slate-500">
                · {{ t('inspector.report.entry.sources', defect.source_count) }}
              </span>
            </header>

            <!--
              Left: the building with the damage marked, given the room of the
              photo it is. Right: the model position above the note - the two
              things the photo cannot say on its own.
            -->
            <div
              class="grid gap-4 p-4 lg:grid-cols-[minmax(0,1.55fr)_minmax(0,1fr)]"
            >
              <figure class="min-w-0">
                <figcaption
                  class="mb-1.5 text-[11px] font-semibold tracking-wide text-slate-400 uppercase"
                >
                  {{ t('inspector.report.entry.building') }}
                </figcaption>
                <!-- The 1920 px copy; the original (10-17 MB) only if there is none. -->
                <DefectMaskOverlay
                  :src="defect.preview_url ?? defect.image_url"
                  :fallback-src="defect.image_url"
                  :shapes="shapesFor(defect)"
                  fit="width"
                  :alt="defect.image_file_path"
                  :empty-label="t('inspector.report.entry.photo')"
                />
              </figure>

              <div class="flex min-w-0 flex-col gap-4">
                <div>
                  <p class="mb-1.5 text-[11px] font-semibold tracking-wide text-slate-400 uppercase">
                    {{ t('inspector.report.entry.location') }}
                  </p>
                  <DefectLocationView
                    v-if="report.model_3d_id"
                    :url="report.model_url"
                    :model-id="report.model_3d_id"
                    :normal="defect.normal"
                    :x="defect.center_x"
                    :y="defect.center_y"
                    :z="defect.center_z"
                    :defect-class="defect.defect_class"
                    @ready="(image) => (stills = { ...stills, [defect.group_id]: image })"
                  />
                </div>

                <div class="flex min-h-0 flex-1 flex-col">
                  <label
                    :for="`report-comment-${defect.defect_id}`"
                    class="mb-1.5 block text-[11px] font-semibold tracking-wide text-slate-400 uppercase"
                  >
                    {{ t('inspector.report.entry.comment') }}
                  </label>
                  <textarea
                    :id="`report-comment-${defect.defect_id}`"
                    v-model="drafts[defect.defect_id]"
                    rows="6"
                    :maxlength="COMMENT_MAX"
                    :placeholder="t('inspector.comment.placeholder')"
                    :disabled="!canEdit"
                    class="min-h-28 w-full flex-1 resize-y rounded-lg border border-slate-300 px-2.5 py-2 text-xs text-slate-800 transition placeholder:text-slate-400 focus:border-blue-500 focus:ring-2 focus:ring-blue-100 focus:outline-none disabled:cursor-not-allowed disabled:bg-slate-50 disabled:text-slate-500"
                  />
                  <div class="mt-1.5 flex items-center justify-between gap-2">
                    <span class="text-[11px] tabular-nums text-slate-400">
                      {{ (drafts[defect.defect_id] ?? '').length }}/{{ COMMENT_MAX }}
                    </span>
                    <button
                      v-if="canEdit"
                      type="button"
                      class="inline-flex items-center gap-1.5 rounded-lg bg-blue-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:opacity-50"
                      :disabled="savingId !== null || !isDirty(defect)"
                      @click="saveComment(defect)"
                    >
                      <span
                        v-if="savingId === defect.defect_id"
                        class="h-3 w-3 animate-spin rounded-full border-2 border-white/40 border-t-white"
                        aria-hidden="true"
                      />
                      {{
                        savingId === defect.defect_id
                          ? t('inspector.comment.saving')
                          : t('inspector.comment.save')
                      }}
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </article>
        </div>
      </template>
    </div>
  </div>
</template>
