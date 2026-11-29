<script setup lang="ts">
/**
 * The profile page: personal details and password, side by side.
 *
 * One page instead of the two tabs it used to be, because both forms edit the
 * same account row (`PATCH /users/me`) and the old split made the page look like
 * a settings section that happened to be missing its header. It renders inside
 * `InspectorLayout`, so the header and footer are the shell's, and its body is
 * as wide as the dashboard's - no narrower centred column of its own.
 *
 * ## Two independent forms
 *
 * Each block owns its submit, in-flight state and messages. Saving details must
 * not touch the password fields, and a failed password change must not discard
 * a half-edited name. The avatar is a third, immediate action: picking a file
 * uploads it straight away and updates the preview, rather than waiting for the
 * details form's Save button (the API has a dedicated photo endpoint).
 *
 * The details form is seeded once and re-seeded after a successful save, when
 * the server's normalised copy is authoritative. It deliberately does *not*
 * watch the store: uploading an avatar also refreshes `auth.user`, and a watcher
 * would overwrite whatever the user had typed but not yet submitted.
 *
 * ## The avatar
 *
 * The API returns an object key, never a URL, so the current photo is rendered
 * through `GET /users/me/photo`, which signs a short-lived URL. Until that
 * resolves - or when the account has no photo at all - the circle shows the
 * account's initials, which is also what the header does. A newly selected file
 * is previewed from a local object URL while it uploads, so the user sees it
 * immediately.
 */

import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'

import { ApiError, describeApiError } from '@/api/client'
import { ACCEPTED_IMAGE_TYPES } from '@/api/projects'
import { getMyProfilePhotoUrl } from '@/api/users'
import AppIcon from '@/components/AppIcon.vue'
import { useAuthStore } from '@/stores/auth'
import type { MyProfileUpdatePayload } from '@/types/api'
import {
  DEFAULT_PHONE_COUNTRY,
  countryOptions,
  dialCodeFor,
  flagEmoji,
  splitPhoneNumber,
} from '@/utils/countries'
import { formatBytes, isAcceptedImage } from '@/utils/files'

/** Mirrors `AVATAR_AVATAR_MAX_BYTES` on the backend: a profile photo, not a drone frame. */
const AVATAR_MAX_BYTES = 5 * 1024 * 1024

/** Mirrors `UserProfileUpdate.password` on the backend (min_length=8). */
const MIN_PASSWORD_LENGTH = 8

const auth = useAuthStore()
const { t, locale } = useI18n()

/** Country names follow the active locale; the codes themselves do not. */
const countries = computed(() => countryOptions(locale.value))

// ------------------------------------------------------------------- details
const form = reactive({
  first_name: '',
  last_name: '',
  phone_number: '',
  uav_type: '',
})

/**
 * Country whose dial code prefixes the phone field.
 *
 * Only a UI helper: the API stores the resulting number as one string.
 */
const phoneCountry = ref(DEFAULT_PHONE_COUNTRY)

const submittingDetails = ref(false)
const detailsError = ref<string | null>(null)
const detailsSuccess = ref<string | null>(null)

function fillFromUser(): void {
  const user = auth.user
  form.first_name = user?.first_name ?? ''
  form.last_name = user?.last_name ?? ''
  const phone = splitPhoneNumber(user?.phone_number, DEFAULT_PHONE_COUNTRY)
  phoneCountry.value = phone.countryCode
  form.phone_number = phone.nationalNumber
  form.uav_type = user?.uav_type ?? ''
}

// Once, not through a watcher: see the module docstring.
fillFromUser()

function orNull(value: string): string | null {
  const trimmed = value.trim()
  return trimmed === '' ? null : trimmed
}

/** Join the selected dial code and the national number into the stored string. */
function composePhone(): string | null {
  const national = form.phone_number.trim()
  if (national === '') return null
  // A full number pasted with its own + prefix wins over the selector.
  if (national.startsWith('+')) return national
  const dialCode = dialCodeFor(phoneCountry.value)
  return dialCode === '' ? national : `${dialCode} ${national}`
}

async function submitDetails(): Promise<void> {
  if (submittingDetails.value) return

  detailsError.value = null
  detailsSuccess.value = null

  submittingDetails.value = true
  const payload: MyProfileUpdatePayload = {
    first_name: orNull(form.first_name),
    last_name: orNull(form.last_name),
    phone_number: composePhone(),
    uav_type: orNull(form.uav_type),
  }

  try {
    await auth.updateProfile(payload)
    // The server collapses whitespace in names, so the
    // saved row - not the submitted strings - is what the form should show.
    fillFromUser()
    detailsSuccess.value = t('profile.details.saved')
  } catch (cause) {
    detailsError.value = describeApiError(cause)
    if (cause instanceof ApiError && cause.isValidationError) {
      detailsError.value = Object.values(cause.fieldErrors)[0] ?? detailsError.value
    }
  } finally {
    submittingDetails.value = false
  }
}

// -------------------------------------------------------------------- avatar
const avatarUrl = ref<string | null>(null)
/** Local preview of a file that is being uploaded right now. */
const avatarPreview = ref<string | null>(null)
const uploadingAvatar = ref(false)
const deletingAvatar = ref(false)
const confirmingAvatarDelete = ref(false)
const avatarError = ref<string | null>(null)
const avatarSuccess = ref<string | null>(null)

const displayedAvatar = computed(() => avatarPreview.value ?? avatarUrl.value)
/** The row has a stored avatar, even if its signed URL has not loaded yet. */
const hasProfilePhoto = computed(() => Boolean(auth.user?.profile_photo_s3_path))

onMounted(loadAvatar)
onBeforeUnmount(releasePreview)

async function loadAvatar(): Promise<void> {
  if (!auth.user?.profile_photo_s3_path) {
    avatarUrl.value = null
    return
  }
  try {
    avatarUrl.value = (await getMyProfilePhotoUrl()).url
  } catch {
    // An unreachable photo must not fail the page: initials are a fine fallback.
    avatarUrl.value = null
  }
}

function releasePreview(): void {
  if (avatarPreview.value !== null) {
    URL.revokeObjectURL(avatarPreview.value)
    avatarPreview.value = null
  }
}

function onAvatarChange(event: Event): void {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  // Allow re-picking the same file after a validation failure or a failed upload.
  input.value = ''
  if (file === undefined) return

  avatarError.value = null
  avatarSuccess.value = null
  confirmingAvatarDelete.value = false

  if (!isAcceptedImage(file)) {
    avatarError.value = t('profile.avatar.invalidFile')
    return
  }
  if (file.size > AVATAR_MAX_BYTES) {
    avatarError.value = t('profile.avatar.tooLarge', {
      size: formatBytes(file.size),
      limit: formatBytes(AVATAR_MAX_BYTES),
    })
    return
  }

  releasePreview()
  avatarPreview.value = URL.createObjectURL(file)
  void uploadAvatar(file)
}

async function uploadAvatar(file: File): Promise<void> {
  uploadingAvatar.value = true
  try {
    await auth.updateProfilePhoto(file)
    // The key changed, so the old signed URL is stale. Ask for a fresh one and
    // only then drop the local preview - otherwise the circle would flash back
    // to initials while the new URL is in flight.
    avatarUrl.value = (await getMyProfilePhotoUrl()).url
    releasePreview()
    confirmingAvatarDelete.value = false
    avatarSuccess.value = t('profile.avatar.updated')
  } catch (cause) {
    // Nothing was saved: drop the local preview so it cannot read as the new
    // avatar, and leave the previous photo (if any) in place.
    releasePreview()
    avatarError.value = describeApiError(cause)
  } finally {
    uploadingAvatar.value = false
  }
}

async function deleteAvatar(): Promise<void> {
  if (deletingAvatar.value || uploadingAvatar.value) return

  deletingAvatar.value = true
  avatarError.value = null
  avatarSuccess.value = null
  try {
    await auth.deleteProfilePhoto()
    // The API removed the object and cleared the key: drop the signed URL so
    // the circle falls back to initials instead of a URL that now 404s.
    avatarUrl.value = null
    releasePreview()
    avatarSuccess.value = t('profile.avatar.deleted')
  } catch (cause) {
    avatarError.value = describeApiError(cause)
  } finally {
    deletingAvatar.value = false
    confirmingAvatarDelete.value = false
  }
}

// ------------------------------------------------------------------ password
const passwordForm = reactive({ current: '', password: '', confirm: '' })
/** Which password fields show their text (the eye toggle, as on sign-in). */
const visiblePasswords = reactive({ current: false, password: false, confirm: false })

/** The three fields, rendered from one template. */
const passwordFields = [
  { key: 'current', id: 'current_password', label: 'profile.password.current', autocomplete: 'current-password' },
  { key: 'password', id: 'new_password', label: 'profile.password.new', autocomplete: 'new-password' },
  { key: 'confirm', id: 'confirm_password', label: 'profile.password.confirm', autocomplete: 'new-password' },
] as const
const submittingPassword = ref(false)
const passwordError = ref<string | null>(null)
const passwordSuccess = ref<string | null>(null)

async function submitPassword(): Promise<void> {
  if (submittingPassword.value) return

  passwordError.value = null
  passwordSuccess.value = null

  if (!passwordForm.current) {
    passwordError.value = t('profile.password.currentRequired')
    return
  }
  if (passwordForm.password.length < MIN_PASSWORD_LENGTH) {
    passwordError.value = t('profile.password.tooShort', { n: MIN_PASSWORD_LENGTH })
    return
  }
  if (passwordForm.password !== passwordForm.confirm) {
    passwordError.value = t('profile.password.mismatch')
    return
  }

  submittingPassword.value = true
  try {
    await auth.changePassword(passwordForm.current, passwordForm.password)
    passwordForm.current = ''
    passwordForm.password = ''
    passwordForm.confirm = ''
    passwordSuccess.value = t('profile.password.saved')
  } catch (cause) {
    passwordError.value = describeApiError(cause)
    if (cause instanceof ApiError && cause.isValidationError) {
      passwordError.value = Object.values(cause.fieldErrors)[0] ?? passwordError.value
    }
  } finally {
    submittingPassword.value = false
  }
}

// A fixed height is what keeps a native <select> the same size as a text input
// in Safari, where the intrinsic select height is otherwise a couple of pixels
// shorter. `leading-5` keeps the text vertically centred inside that height.
const inputClass =
  'mt-1.5 block h-10 w-full rounded-lg border border-slate-300 bg-white px-3 text-sm leading-5 text-slate-900 shadow-xs transition placeholder:text-slate-400 focus:border-blue-500 focus:ring-2 focus:ring-blue-500/30 focus:outline-none disabled:bg-slate-50 disabled:text-slate-400'

const phoneCodeClass =
  'h-10 w-32 shrink-0 rounded-l-lg border border-slate-300 bg-white px-2 text-sm leading-5 text-slate-900 shadow-xs transition focus:border-blue-500 focus:ring-2 focus:ring-blue-500/30 focus:outline-none disabled:bg-slate-50 disabled:text-slate-400'

const phoneNumberClass =
  'h-10 min-w-0 flex-1 rounded-r-lg border border-l-0 border-slate-300 bg-white px-3 text-sm leading-5 text-slate-900 shadow-xs transition placeholder:text-slate-400 focus:border-blue-500 focus:ring-2 focus:ring-blue-500/30 focus:outline-none disabled:bg-slate-50 disabled:text-slate-400'
</script>

<template>
  <div class="space-y-8">
    <header>
      <p class="text-xs font-medium tracking-wide text-slate-500 uppercase">
        {{ t('profile.eyebrow') }}
      </p>
      <h1 class="mt-1 text-2xl font-semibold tracking-tight text-slate-900">
        {{ t('profile.title') }}
      </h1>
      <p class="mt-1.5 text-sm text-slate-500">
        {{ t('profile.subtitle') }}
      </p>
    </header>

    <!-- `grid-cols-1` + `min-w-0`: an implicit grid column grows to its widest
         content (the phone row), which pushed the cards past the right edge on a
         phone while the left kept its margin. -->
    <div class="grid grid-cols-1 items-start gap-6 lg:grid-cols-3">
      <!--
        Personal details. Two thirds of the row because it holds the avatar and
        five fields; the password form is one short column beside it.
      -->
      <form
        class="min-w-0 space-y-6 rounded-2xl border border-slate-200 bg-white p-6 shadow-sm sm:p-8 lg:col-span-2"
        @submit.prevent="submitDetails"
      >
        <div>
          <h2 class="text-base font-semibold text-slate-900">
            {{ t('profile.details.title') }}
          </h2>
        </div>

        <!-- Avatar -->
        <div class="flex flex-col gap-5 border-b border-slate-100 pb-6 sm:flex-row sm:items-center">
          <div class="relative shrink-0">
            <img
              v-if="displayedAvatar"
              :src="displayedAvatar"
              :alt="t('profile.avatar.alt')"
              class="h-28 w-28 rounded-full border border-slate-200 object-cover shadow-sm sm:h-40 sm:w-40"
            />
            <span
              v-else
              class="inline-flex h-28 w-28 items-center justify-center rounded-full bg-slate-200 text-3xl font-semibold text-slate-600 ring-1 ring-slate-300 ring-inset sm:h-40 sm:w-40 sm:text-4xl"
            >
              {{ auth.initials || '?' }}
            </span>
            <span
              v-if="uploadingAvatar || deletingAvatar"
              class="absolute inset-0 flex items-center justify-center rounded-full bg-slate-900/40"
            >
              <span
                class="h-9 w-9 animate-spin rounded-full border-2 border-white/40 border-t-white"
                aria-hidden="true"
              />
              <span class="sr-only">
                {{
                  uploadingAvatar
                    ? t('profile.avatar.loading')
                    : t('profile.avatar.deleting')
                }}
              </span>
            </span>
          </div>

          <div class="min-w-0">
            <p class="text-sm font-medium text-slate-900">{{ t('profile.avatar.title') }}</p>
            <p class="mt-0.5 text-xs text-slate-500">
              {{ t('profile.avatar.formats', { size: formatBytes(AVATAR_MAX_BYTES) }) }}
            </p>

            <div class="mt-3 flex flex-wrap items-center gap-2">
              <label
                class="inline-flex cursor-pointer items-center gap-2 rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-50 focus-within:outline-2 focus-within:outline-offset-2 focus-within:outline-blue-600"
                :class="uploadingAvatar || deletingAvatar ? 'pointer-events-none opacity-60' : ''"
              >
                <AppIcon name="upload" class="h-4 w-4" />
                {{
                  uploadingAvatar
                    ? t('profile.avatar.uploading')
                    : displayedAvatar
                      ? t('profile.avatar.replace')
                      : t('profile.avatar.upload')
                }}
                <input
                  type="file"
                  class="sr-only"
                  :accept="ACCEPTED_IMAGE_TYPES"
                  :disabled="uploadingAvatar || deletingAvatar"
                  @change="onAvatarChange"
                />
              </label>

              <button
                v-if="hasProfilePhoto && !uploadingAvatar && !confirmingAvatarDelete"
                type="button"
                class="inline-flex items-center gap-2 rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm font-medium text-slate-600 transition hover:border-red-200 hover:bg-red-50 hover:text-red-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-red-500 disabled:cursor-not-allowed disabled:opacity-50"
                :disabled="deletingAvatar"
                @click="confirmingAvatarDelete = true"
              >
                <AppIcon name="trash" class="h-4 w-4" />
                {{ t('profile.avatar.delete') }}
              </button>

              <template v-else-if="confirmingAvatarDelete">
                <span class="text-sm text-red-700">
                  {{ t('profile.avatar.deleteConfirm') }}
                </span>
                <button
                  type="button"
                  class="inline-flex items-center gap-2 rounded-lg bg-red-600 px-3 py-2 text-sm font-semibold text-white transition hover:bg-red-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-red-600 disabled:cursor-not-allowed disabled:bg-red-400"
                  :disabled="deletingAvatar"
                  @click="deleteAvatar"
                >
                  <span
                    v-if="deletingAvatar"
                    class="h-4 w-4 animate-spin rounded-full border-2 border-white/40 border-t-white"
                    aria-hidden="true"
                  />
                  {{
                    deletingAvatar
                      ? t('profile.avatar.deleting')
                      : t('profile.avatar.deleteConfirmAction')
                  }}
                </button>
                <button
                  type="button"
                  class="rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-50 disabled:opacity-50"
                  :disabled="deletingAvatar"
                  @click="confirmingAvatarDelete = false"
                >
                  {{ t('common.cancel') }}
                </button>
              </template>
            </div>

            <p v-if="avatarError" role="alert" class="mt-2 text-sm text-red-600">
              {{ avatarError }}
            </p>
            <p v-if="avatarSuccess" role="status" class="mt-2 text-sm text-emerald-700">
              {{ avatarSuccess }}
            </p>
          </div>
        </div>

        <div
          v-if="detailsError"
          role="alert"
          class="flex items-start gap-2.5 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700"
        >
          <AppIcon name="alert" class="mt-0.5 h-4 w-4 shrink-0" />
          <span>{{ detailsError }}</span>
        </div>

        <div
          v-if="detailsSuccess"
          role="status"
          class="rounded-lg border border-emerald-200 bg-emerald-50 p-3 text-sm text-emerald-700"
        >
          {{ detailsSuccess }}
        </div>

        <div class="grid gap-5 sm:grid-cols-2">
          <div>
            <label for="first_name" class="block text-sm font-medium text-slate-700">
              {{ t('profile.details.firstName') }}
            </label>
            <input
              id="first_name"
              v-model="form.first_name"
              type="text"
              name="first_name"
              autocomplete="given-name"
              maxlength="100"
              :disabled="submittingDetails"
              :class="inputClass"
            />
          </div>

          <div>
            <label for="last_name" class="block text-sm font-medium text-slate-700">
              {{ t('profile.details.lastName') }}
            </label>
            <input
              id="last_name"
              v-model="form.last_name"
              type="text"
              name="last_name"
              autocomplete="family-name"
              maxlength="100"
              :disabled="submittingDetails"
              :class="inputClass"
            />
          </div>

          <div class="sm:col-span-2">
            <label for="profile-email" class="block text-sm font-medium text-slate-700">
              {{ t('profile.details.email') }}
            </label>
            <input
              id="profile-email"
              :value="auth.user?.email ?? ''"
              type="email"
              autocomplete="email"
              disabled
              :class="inputClass"
            />
            <p class="mt-1.5 text-xs text-slate-500">
              {{ t('profile.details.emailHint') }}
            </p>
          </div>

          <div class="sm:col-span-2">
            <label for="phone_number" class="block text-sm font-medium text-slate-700">
              {{ t('profile.details.phone') }}
            </label>
            <div class="mt-1.5 flex">
              <select
                v-model="phoneCountry"
                :disabled="submittingDetails"
                :aria-label="t('profile.details.phoneCodeLabel')"
                :title="t('profile.details.phoneCodeLabel')"
                :class="phoneCodeClass"
              >
                <option v-for="option in countries" :key="option.code" :value="option.code">
                  {{ flagEmoji(option.code) }} {{ option.dialCode }}
                </option>
              </select>
              <input
                id="phone_number"
                v-model="form.phone_number"
                type="tel"
                name="phone_number"
                autocomplete="tel-national"
                maxlength="24"
                :placeholder="t('profile.details.phonePlaceholder')"
                :disabled="submittingDetails"
                :class="phoneNumberClass"
              />
            </div>
            <p class="mt-1.5 text-xs text-slate-500">
              {{ t('profile.details.phoneHint') }}
            </p>
          </div>

          <!-- The drone the inspector flies: printed in every inspection report. -->
          <div class="sm:col-span-2">
            <label for="uav_type" class="block text-sm font-medium text-slate-700">
              {{ t('profile.details.uavType') }}
            </label>
            <input
              id="uav_type"
              v-model="form.uav_type"
              type="text"
              name="uav_type"
              autocomplete="off"
              maxlength="100"
              :placeholder="t('profile.details.uavTypePlaceholder')"
              :disabled="submittingDetails"
              :class="inputClass"
            />
            <p class="mt-1.5 text-xs text-slate-500">
              {{ t('profile.details.uavTypeHint') }}
            </p>
          </div>
        </div>

        <div class="flex justify-end border-t border-slate-100 pt-5">
          <button
            type="submit"
            :disabled="submittingDetails"
            class="inline-flex items-center justify-center gap-2 rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white shadow-sm transition hover:bg-blue-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600 disabled:cursor-not-allowed disabled:bg-blue-400"
          >
            <span
              v-if="submittingDetails"
              class="h-4 w-4 animate-spin rounded-full border-2 border-white/40 border-t-white"
              aria-hidden="true"
            />
            {{ submittingDetails ? t('profile.details.saving') : t('profile.details.save') }}
          </button>
        </div>
      </form>

      <!-- Password: its own form, so saving one block never blocks the other. -->
      <form
        class="min-w-0 space-y-5 self-start rounded-2xl border border-slate-200 bg-white p-6 shadow-sm sm:p-8"
        @submit.prevent="submitPassword"
      >
        <div>
          <h2 class="text-base font-semibold text-slate-900">
            {{ t('profile.password.title') }}
          </h2>
          <p class="mt-1 text-sm text-slate-500">
            {{ t('profile.password.subtitle') }}
          </p>
        </div>

        <div
          v-if="passwordError"
          role="alert"
          class="flex items-start gap-2.5 rounded-lg border border-red-200 bg-red-50 p-3 text-sm text-red-700"
        >
          <AppIcon name="alert" class="mt-0.5 h-4 w-4 shrink-0" />
          <span>{{ passwordError }}</span>
        </div>

        <div
          v-if="passwordSuccess"
          role="status"
          class="rounded-lg border border-emerald-200 bg-emerald-50 p-3 text-sm text-emerald-700"
        >
          {{ passwordSuccess }}
        </div>

        <!-- The eye toggle only flips the input type, as on the sign-in page. -->
        <div v-for="field in passwordFields" :key="field.key">
          <label :for="field.id" class="block text-sm font-medium text-slate-700">
            {{ t(field.label) }}
          </label>
          <div class="relative mt-1.5">
            <input
              :id="field.id"
              v-model="passwordForm[field.key]"
              :type="visiblePasswords[field.key] ? 'text' : 'password'"
              :name="field.id"
              :autocomplete="field.autocomplete"
              :minlength="field.key === 'current' ? undefined : MIN_PASSWORD_LENGTH"
              required
              :disabled="submittingPassword"
              placeholder="••••••••"
              class="block h-10 w-full rounded-lg border border-slate-300 bg-white pr-10 pl-3 text-sm leading-5 text-slate-900 shadow-xs transition placeholder:text-slate-400 focus:border-blue-500 focus:ring-2 focus:ring-blue-500/30 focus:outline-none disabled:bg-slate-50 disabled:text-slate-400"
            />
            <button
              type="button"
              :aria-pressed="visiblePasswords[field.key]"
              :aria-label="visiblePasswords[field.key] ? t('auth.login.hidePassword') : t('auth.login.showPassword')"
              :title="visiblePasswords[field.key] ? t('auth.login.hidePassword') : t('auth.login.showPassword')"
              :disabled="submittingPassword"
              class="absolute inset-y-0 right-0 flex items-center rounded-r-lg px-3 text-slate-400 transition hover:text-slate-600 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-blue-600 disabled:cursor-not-allowed"
              @click="visiblePasswords[field.key] = !visiblePasswords[field.key]"
            >
              <AppIcon :name="visiblePasswords[field.key] ? 'eyeOff' : 'eye'" class="h-4 w-4" />
            </button>
          </div>
          <p v-if="field.key === 'password'" class="mt-1.5 text-xs text-slate-500">
            {{ t('profile.password.hint', { n: MIN_PASSWORD_LENGTH }) }}
          </p>
        </div>

        <div class="border-t border-slate-100 pt-5">
          <button
            type="submit"
            :disabled="submittingPassword"
            class="inline-flex w-full items-center justify-center gap-2 rounded-lg bg-blue-600 px-4 py-2.5 text-sm font-semibold text-white shadow-sm transition hover:bg-blue-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600 disabled:cursor-not-allowed disabled:bg-blue-400"
          >
            <span
              v-if="submittingPassword"
              class="h-4 w-4 animate-spin rounded-full border-2 border-white/40 border-t-white"
              aria-hidden="true"
            />
            {{ submittingPassword ? t('profile.password.saving') : t('profile.password.submit') }}
          </button>
        </div>
      </form>
    </div>
  </div>
</template>
