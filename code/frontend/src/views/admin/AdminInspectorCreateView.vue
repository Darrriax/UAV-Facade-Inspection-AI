<script setup lang="ts">
/**
 * Create an Inspector account.
 *
 * The Admin chooses the email and the initial password and then passes them on
 * to the Inspector by whatever channel they like. Sending the credentials is
 * deliberately not part of this screen: the app has no mail flow, and an
 * automatic one would need a password that the Admin has already seen.
 */

import { ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'

import { describeApiError } from '@/api/client'
import { createUser } from '@/api/users'
import AppIcon from '@/components/AppIcon.vue'
import { useToasts } from '@/composables/useToasts'
import { ROUTE_NAMES } from '@/router/routes/names'

/** Mirrors `UserCreate.password` on the backend (min_length=8). */
const MIN_PASSWORD_LENGTH = 8

const router = useRouter()
const toast = useToasts()
const { t } = useI18n()

const form = ref({ email: '', password: '' })
const submitting = ref(false)
const errorMessage = ref<string | null>(null)

async function submit(): Promise<void> {
  if (submitting.value) return
  submitting.value = true
  errorMessage.value = null
  try {
    // Role is left to the server default (Inspector): this screen only creates Inspectors.
    const created = await createUser({
      email: form.value.email.trim(),
      password: form.value.password,
    })
    toast.success(t('admin.createInspector.toast.created', { email: created.email }))
    void router.push({ name: ROUTE_NAMES.adminInspectorDetail, params: { userId: created.id } })
  } catch (cause) {
    errorMessage.value = describeApiError(cause)
  } finally {
    submitting.value = false
  }
}

function cancel(): void {
  void router.push({ name: ROUTE_NAMES.adminInspectors })
}

const inputClass =
  'mt-1.5 block w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 shadow-xs transition placeholder:text-slate-400 focus:border-blue-500 focus:ring-2 focus:ring-blue-500/30 focus:outline-none disabled:bg-slate-50 disabled:text-slate-400'
</script>

<template>
  <div class="mx-auto max-w-lg space-y-6">
    <header>
      <h1 class="text-2xl font-semibold tracking-tight text-slate-900">{{ t('admin.createInspector.title') }}</h1>
      <p class="mt-1 text-sm text-slate-500">{{ t('admin.createInspector.subtitle') }}</p>
    </header>

    <form
      class="space-y-5 rounded-2xl border border-slate-200 bg-white p-6 shadow-sm"
      @submit.prevent="submit"
    >
      <div
        v-if="errorMessage"
        role="alert"
        class="flex items-start gap-2.5 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700"
      >
        <AppIcon name="alert" class="mt-0.5 h-4 w-4 shrink-0" />
        <span>{{ errorMessage }}</span>
      </div>

      <div>
        <label for="inspector-email" class="block text-sm font-medium text-slate-700">
          {{ t('admin.createInspector.email') }}
        </label>
        <input
          id="inspector-email"
          v-model="form.email"
          type="email"
          name="email"
          autocomplete="off"
          required
          :disabled="submitting"
          placeholder="inspector@example.com"
          :class="inputClass"
        />
      </div>

      <div>
        <label for="inspector-password" class="block text-sm font-medium text-slate-700">
          {{ t('admin.createInspector.password') }}
        </label>
        <input
          id="inspector-password"
          v-model="form.password"
          type="password"
          name="new-password"
          autocomplete="new-password"
          required
          :minlength="MIN_PASSWORD_LENGTH"
          :disabled="submitting"
          :class="inputClass"
        />
        <p class="mt-1.5 text-xs text-slate-500">
          {{ t('admin.createInspector.passwordHint', { n: MIN_PASSWORD_LENGTH }) }}
        </p>
      </div>

      <p class="rounded-lg bg-slate-50 p-3 text-xs text-slate-600">
        {{ t('admin.createInspector.handoffNote') }}
      </p>

      <div class="flex items-center justify-end gap-3 pt-2">
        <button
          type="button"
          class="rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-50"
          :disabled="submitting"
          @click="cancel"
        >
          {{ t('admin.createInspector.cancel') }}
        </button>
        <button
          type="submit"
          class="inline-flex items-center gap-2 rounded-lg bg-blue-600 px-4 py-2 text-sm font-semibold text-white shadow-sm transition hover:bg-blue-700 disabled:cursor-not-allowed disabled:bg-blue-400"
          :disabled="submitting"
        >
          <span
            v-if="submitting"
            class="h-4 w-4 animate-spin rounded-full border-2 border-white/40 border-t-white"
            aria-hidden="true"
          />
          {{ submitting ? t('admin.createInspector.submitting') : t('admin.createInspector.submit') }}
        </button>
      </div>
    </form>
  </div>
</template>
