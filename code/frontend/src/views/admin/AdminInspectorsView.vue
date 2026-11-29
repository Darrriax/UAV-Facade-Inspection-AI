<script setup lang="ts">
/**
 * Admin inspector screen: accounts on the left, the selected account's projects
 * on the right.
 *
 * The selection lives in the route (`/admin/inspectors/:userId`), so a selected
 * account survives a reload and can be linked to. `/admin/inspectors` with no id
 * selects the first account.
 *
 * Activation is a PATCH of `is_active`. Deactivating is reversible and does not
 * delete anything: the account keeps its projects, and the API rejects its
 * tokens on the next request. An Admin cannot deactivate their own account from
 * this screen - the switch is disabled for that row, so the screen cannot lock
 * the only signed-in Admin out.
 *
 * Storage is not shown here. Projects carry frame and defect counts, not byte
 * sizes, so "how much space this account uses" has no field to read from yet.
 */

import { computed, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'

import { describeApiError } from '@/api/client'
import { listProjects } from '@/api/projects'
import { listUsers, updateUser } from '@/api/users'
import AppIcon from '@/components/AppIcon.vue'
import { useToasts } from '@/composables/useToasts'
import { dateLocaleFor } from '@/i18n'
import { ROUTE_NAMES } from '@/router/routes/names'
import { useAuthStore } from '@/stores/auth'
import type { Project, User } from '@/types/api'
import { projectDefectCount } from '@/utils/defects'
import { formatDate } from '@/utils/format'
import { projectStatusStyle } from '@/utils/projectStatus'

const props = defineProps<{
  /** Selected account id from the route; absent on `/admin/inspectors`. */
  userId?: string
}>()

/** Bounded, like the dashboard: a screen that says what it shows beats silent paging. */
const PAGE_SIZE = 100

const auth = useAuthStore()
const router = useRouter()
const toast = useToasts()
const { t, locale } = useI18n()

const users = ref<User[]>([])
const usersTotal = ref(0)
const usersLoading = ref(true)
const usersError = ref<string | null>(null)

const projects = ref<Project[]>([])
const projectsLoading = ref(false)
const projectsError = ref<string | null>(null)

/** Account id whose activation PATCH is in flight. */
const togglingId = ref<string | null>(null)

const selectedUser = computed(() => users.value.find((user) => user.id === props.userId) ?? null)

const totals = computed(() =>
  projects.value.reduce(
    (sum, project) => ({
      photos: sum.photos + project.stats.total_images,
      defects: sum.defects + (projectDefectCount(project.stats, project.needs_3d_model) ?? 0),
    }),
    { photos: 0, defects: 0 },
  ),
)

onMounted(loadUsers)

watch(() => props.userId, () => void loadProjects(), { immediate: true })

async function loadUsers(): Promise<void> {
  usersLoading.value = true
  usersError.value = null
  try {
    const page = await listUsers({ role: 'inspector', limit: PAGE_SIZE })
    users.value = page.items
    usersTotal.value = page.total
    // No selection in the URL yet: open the first account rather than an empty pane.
    const first = page.items[0]
    if (props.userId === undefined && first !== undefined) {
      void router.replace({ name: ROUTE_NAMES.adminInspectorDetail, params: { userId: first.id } })
    }
  } catch (cause) {
    usersError.value = describeApiError(cause)
  } finally {
    usersLoading.value = false
  }
}

async function loadProjects(): Promise<void> {
  const userId = props.userId
  projects.value = []
  projectsError.value = null
  if (userId === undefined) return

  projectsLoading.value = true
  try {
    const page = await listProjects({ owner_id: userId, limit: PAGE_SIZE })
    // The selection may have moved on while this request was in flight.
    if (props.userId !== userId) return
    projects.value = page.items
  } catch (cause) {
    if (props.userId === userId) projectsError.value = describeApiError(cause)
  } finally {
    if (props.userId === userId) projectsLoading.value = false
  }
}

function select(user: User): void {
  if (user.id === props.userId) return
  void router.push({ name: ROUTE_NAMES.adminInspectorDetail, params: { userId: user.id } })
}

function openCreate(): void {
  void router.push({ name: ROUTE_NAMES.adminInspectorNew })
}

function isSelf(user: User): boolean {
  return auth.user?.id === user.id
}

async function toggleActive(user: User): Promise<void> {
  if (togglingId.value !== null || isSelf(user)) return
  togglingId.value = user.id
  try {
    const updated = await updateUser(user.id, { is_active: !user.is_active })
    users.value = users.value.map((existing) => (existing.id === updated.id ? updated : existing))
    toast.success(
      t(updated.is_active ? 'admin.inspectors.toast.activated' : 'admin.inspectors.toast.deactivated', {
        email: updated.email,
      }),
    )
  } catch (cause) {
    toast.error(t('admin.inspectors.toast.toggleFailed'), describeApiError(cause))
  } finally {
    togglingId.value = null
  }
}

function fullName(user: User): string {
  return [user.first_name, user.last_name].filter(Boolean).join(' ')
}
</script>

<template>
  <div class="space-y-6">
    <header class="flex flex-wrap items-end justify-between gap-4">
      <div>
        <h1 class="text-2xl font-semibold tracking-tight text-slate-900">{{ t('admin.inspectors.title') }}</h1>
        <p class="mt-1 text-sm text-slate-500">
          {{ t('admin.inspectors.count', { n: usersTotal }, usersTotal) }}
        </p>
      </div>
      <button
        type="button"
        class="inline-flex items-center gap-2 rounded-lg bg-blue-600 px-4 py-2 text-sm font-semibold text-white shadow-sm transition hover:bg-blue-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600"
        @click="openCreate"
      >
        <AppIcon name="plus" class="h-4 w-4" />
        {{ t('admin.inspectors.newButton') }}
      </button>
    </header>

    <div class="grid gap-6 lg:grid-cols-[20rem_minmax(0,1fr)]">
      <!-- Left: accounts -->
      <section class="rounded-2xl border border-slate-200 bg-white shadow-sm" :aria-label="t('admin.inspectors.listLabel')">
        <div v-if="usersLoading" class="p-6 text-sm text-slate-500">{{ t('admin.inspectors.loading') }}</div>
        <div v-else-if="usersError" role="alert" class="p-6 text-sm text-red-700">{{ usersError }}</div>
        <p v-else-if="users.length === 0" class="p-6 text-sm text-slate-500">{{ t('admin.inspectors.empty') }}</p>
        <ul v-else class="divide-y divide-slate-100">
          <li v-for="user in users" :key="user.id" class="flex items-center gap-2 px-3 py-3">
            <button
              type="button"
              class="flex min-w-0 flex-1 flex-col rounded-lg px-2 py-1 text-left transition hover:bg-slate-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600"
              :class="user.id === props.userId ? 'bg-blue-50 ring-1 ring-blue-200' : ''"
              :aria-current="user.id === props.userId ? 'true' : undefined"
              @click="select(user)"
            >
              <span class="truncate text-sm font-medium text-slate-900">{{ user.email }}</span>
              <span class="truncate text-xs text-slate-500">
                {{ fullName(user) || t('admin.inspectors.noName') }}
                · {{ formatDate(user.created_at, dateLocaleFor(locale)) }}
              </span>
            </button>

            <span
              class="shrink-0 rounded-full px-2 py-0.5 text-[11px] font-medium ring-1 ring-inset"
              :class="user.is_active ? 'bg-emerald-50 text-emerald-700 ring-emerald-200' : 'bg-slate-100 text-slate-600 ring-slate-300'"
            >
              {{ user.is_active ? t('admin.inspectors.active') : t('admin.inspectors.inactive') }}
            </span>

            <button
              type="button"
              class="shrink-0 rounded-lg border border-slate-300 px-2.5 py-1 text-xs font-medium text-slate-700 transition hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600 disabled:cursor-not-allowed disabled:opacity-50"
              :disabled="togglingId !== null || isSelf(user)"
              :title="isSelf(user) ? t('admin.inspectors.selfToggleHint') : undefined"
              @click="toggleActive(user)"
            >
              {{ user.is_active ? t('admin.inspectors.deactivate') : t('admin.inspectors.activate') }}
            </button>
          </li>
        </ul>
      </section>

      <!-- Right: the selected account's projects -->
      <section class="min-w-0 rounded-2xl border border-slate-200 bg-white shadow-sm">
        <div v-if="!selectedUser" class="p-8 text-sm text-slate-500">
          {{ usersLoading ? t('admin.inspectors.loading') : t('admin.inspectors.selectPrompt') }}
        </div>

        <template v-else>
          <div class="border-b border-slate-100 p-6">
            <h2 class="text-lg font-semibold text-slate-900">{{ selectedUser.email }}</h2>
            <p class="mt-0.5 text-sm text-slate-500">
              {{ fullName(selectedUser) || t('admin.inspectors.noName') }}
              · {{ t('admin.inspectors.createdOn', { date: formatDate(selectedUser.created_at, dateLocaleFor(locale)) }) }}
            </p>

            <dl class="mt-5 grid grid-cols-3 gap-3 text-center">
              <div class="rounded-lg bg-slate-50 p-3">
                <dt class="text-xs text-slate-500">{{ t('admin.inspectors.summary.projects') }}</dt>
                <dd class="mt-1 text-xl font-semibold text-slate-900">{{ projects.length }}</dd>
              </div>
              <div class="rounded-lg bg-slate-50 p-3">
                <dt class="text-xs text-slate-500">{{ t('admin.inspectors.summary.photos') }}</dt>
                <dd class="mt-1 text-xl font-semibold text-slate-900">{{ totals.photos }}</dd>
              </div>
              <div class="rounded-lg bg-slate-50 p-3">
                <dt class="text-xs text-slate-500">{{ t('admin.inspectors.summary.defects') }}</dt>
                <dd class="mt-1 text-xl font-semibold text-slate-900">{{ totals.defects }}</dd>
              </div>
            </dl>
          </div>

          <div v-if="projectsLoading" class="p-6 text-sm text-slate-500">{{ t('admin.inspectors.loading') }}</div>
          <div v-else-if="projectsError" role="alert" class="p-6 text-sm text-red-700">{{ projectsError }}</div>
          <p v-else-if="projects.length === 0" class="p-6 text-sm text-slate-500">
            {{ t('admin.inspectors.noProjects') }}
          </p>
          <ul v-else class="divide-y divide-slate-100">
            <li v-for="project in projects" :key="project.id" class="flex items-center gap-4 px-6 py-4">
              <div class="min-w-0 flex-1">
                <p class="truncate text-sm font-medium text-slate-900">{{ project.name }}</p>
                <p class="mt-0.5 text-xs text-slate-500">
                  {{ t('inspector.counts.photos', { n: project.stats.total_images }, project.stats.total_images) }}
                  ·
                  {{
                    projectDefectCount(project.stats, project.needs_3d_model) === null
                      ? '—'
                      : t(
                          'inspector.counts.defects',
                          { n: projectDefectCount(project.stats, project.needs_3d_model) ?? 0 },
                          projectDefectCount(project.stats, project.needs_3d_model) ?? 0,
                        )
                  }}
                  · {{ formatDate(project.created_at, dateLocaleFor(locale)) }}
                </p>
              </div>
              <span
                class="shrink-0 rounded-full px-2.5 py-0.5 text-xs font-medium ring-1 ring-inset"
                :class="projectStatusStyle(project.status).badge"
              >
                {{ t(projectStatusStyle(project.status).labelKey) }}
              </span>
            </li>
          </ul>
        </template>
      </section>
    </div>
  </div>
</template>
