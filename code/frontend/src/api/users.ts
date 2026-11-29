/**
 * Account endpoints.
 *
 * Two surfaces live here, matching the backend: the Admin-only administration
 * calls (`/users`) and the self-service profile calls (`/users/me`). Both are
 * just typed wrappers - the store owns the session state, not this module.
 */

import { apiRequest } from './client'
import type {
  MyProfileUpdatePayload,
  Page,
  PresignedUrl,
  User,
  UserCreatePayload,
  UserListQuery,
  UserUpdatePayload,
} from '@/types/api'

// ------------------------------------------------------------------- profile
/** `PATCH /users/me` - names, country, age, phone, password, photo key. */
export function updateMyProfile(payload: MyProfileUpdatePayload): Promise<User> {
  return apiRequest<User>('/users/me', { method: 'PATCH', body: payload })
}

/**
 * `POST /users/me/photo` - upload the caller's avatar.
 *
 * The part name is `file` (singular) because the endpoint binds one
 * `UploadFile`. Re-uploading replaces the previous object; the response is the
 * updated account row, so the caller adopts the new `profile_photo_s3_path`
 * from the server instead of assuming a key.
 */
export function uploadMyProfilePhoto(file: File, signal?: AbortSignal): Promise<User> {
  const form = new FormData()
  form.append('file', file, file.name)
  return apiRequest<User>('/users/me/photo', { method: 'POST', form, signal })
}

/**
 * `DELETE /users/me/photo` - remove the caller's avatar.
 *
 * The API deletes the stored object, clears `profile_photo_s3_path` and returns
 * the updated account row, so the store can drop the previous signed URL
 * without guessing. Calling it for an account that has no photo is a no-op.
 */
export function deleteMyProfilePhoto(): Promise<User> {
  return apiRequest<User>('/users/me/photo', { method: 'DELETE' })
}

/**
 * `GET /users/me/photo` - a short-lived URL for the caller's avatar.
 *
 * Requested per render, not stored: the API keeps only the object key and the
 * URL expires. A 404 means no photo has been uploaded yet, which is the cue to
 * draw initials instead.
 */
export function getMyProfilePhotoUrl(signal?: AbortSignal): Promise<PresignedUrl> {
  return apiRequest<PresignedUrl>('/users/me/photo', { signal })
}

// --------------------------------------------------------------------- admin
/** `GET /users` - Admin only. Pass `role: 'inspector'` for the dashboard list. */
export function listUsers(
  query: UserListQuery = {},
  signal?: AbortSignal,
): Promise<Page<User>> {
  return apiRequest<Page<User>>('/users', { query: { ...query }, signal })
}

/** `POST /users` - Admin creates an Inspector account with a password. */
export function createUser(payload: UserCreatePayload): Promise<User> {
  return apiRequest<User>('/users', { method: 'POST', body: payload })
}

/** `GET /users/{id}` - Admins may read anyone; others only themselves. */
export function getUser(userId: string, signal?: AbortSignal): Promise<User> {
  return apiRequest<User>(`/users/${userId}`, { signal })
}

/**
 * `PATCH /users/{id}` - Admin-only in practice for `role` and `is_active`.
 * Deactivating an Inspector is `{ is_active: false }` on this endpoint; their
 * existing tokens stop working immediately (checked on every request).
 */
export function updateUser(userId: string, payload: UserUpdatePayload): Promise<User> {
  return apiRequest<User>(`/users/${userId}`, { method: 'PATCH', body: payload })
}

/** `DELETE /users/{id}` - cascades to the account's projects and images. */
export function deleteUser(userId: string): Promise<void> {
  return apiRequest<void>(`/users/${userId}`, { method: 'DELETE' })
}
