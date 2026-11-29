<script setup lang="ts">
/**
 * Shell for the Admin area.
 *
 * The Admin counterpart of `InspectorLayout`: the same chrome (brand, language
 * switch, account block, sign-out) with the Admin's own navigation. The two
 * shells are kept separate on purpose - an Admin never sees the Inspector's
 * project navigation, and an Inspector never reaches this layout at all (the
 * route guard sends them to /forbidden).
 */

import { ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink, RouterView, useRouter } from 'vue-router'

import AppIcon from '@/components/AppIcon.vue'
import LanguageSwitcher from '@/components/LanguageSwitcher.vue'
import type { IconName } from '@/components/icons'
import { ROUTE_NAMES, type RouteName } from '@/router/routes/names'
import { useAuthStore } from '@/stores/auth'

const auth = useAuthStore()
const router = useRouter()
const { t } = useI18n()
const mobileMenuOpen = ref(false)

const navItems: readonly { name: RouteName; labelKey: string; icon: IconName }[] = [
  { name: ROUTE_NAMES.adminInspectors, labelKey: 'admin.nav.inspectors', icon: 'user' },
]

function signOut(): void {
  mobileMenuOpen.value = false
  auth.logout()
  void router.push({ name: ROUTE_NAMES.login })
}
</script>

<template>
  <div class="flex min-h-screen flex-col bg-slate-50">
    <header class="sticky top-0 z-30 border-b border-slate-200 bg-white/95 backdrop-blur-sm">
      <div class="mx-auto flex h-16 w-full max-w-7xl items-center gap-3 px-4 sm:px-6 lg:px-8">
        <RouterLink :to="{ name: ROUTE_NAMES.adminInspectors }" class="flex shrink-0 items-center">
          <span class="text-base font-semibold tracking-tight text-slate-900">
            {{ t('app.name') }}
          </span>
          <span class="ml-2 rounded-md bg-slate-900 px-1.5 py-0.5 text-[10px] font-semibold tracking-wide text-white uppercase">
            {{ t('admin.badge') }}
          </span>
        </RouterLink>

        <nav class="ml-2 hidden items-center gap-1 md:flex" :aria-label="t('nav.main')">
          <RouterLink
            v-for="item in navItems"
            :key="item.name"
            :to="{ name: item.name }"
            class="inline-flex items-center gap-2 rounded-lg px-3 py-2 text-sm font-medium text-slate-600 transition hover:bg-slate-100 hover:text-slate-900"
            active-class="bg-blue-50 text-blue-700 hover:bg-blue-50 hover:text-blue-700"
          >
            <AppIcon :name="item.icon" class="h-4 w-4" />
            {{ t(item.labelKey) }}
          </RouterLink>
        </nav>

        <div class="ml-auto flex items-center gap-2">
          <LanguageSwitcher />

          <div class="hidden items-center gap-2.5 px-2 py-1.5 sm:flex">
            <span
              class="inline-flex h-8 w-8 items-center justify-center rounded-full bg-slate-200 text-xs font-semibold text-slate-700 ring-1 ring-slate-300 ring-inset"
            >
              {{ auth.initials || '?' }}
            </span>
            <span class="hidden text-left leading-tight lg:block">
              <span class="block text-sm font-medium text-slate-900">{{ auth.fullName }}</span>
              <span class="block text-xs text-slate-500">{{ auth.role ? t(`roles.${auth.role}`) : '—' }}</span>
            </span>
          </div>

          <button
            type="button"
            class="hidden items-center gap-2 rounded-lg border border-slate-300 px-3 py-2 text-sm font-medium text-slate-700 transition hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue-600 sm:inline-flex"
            @click="signOut"
          >
            <AppIcon name="logOut" class="h-4 w-4" />
            {{ t('nav.logout') }}
          </button>

          <button
            type="button"
            class="inline-flex h-10 w-10 items-center justify-center rounded-lg text-slate-600 transition hover:bg-slate-100 md:hidden"
            :aria-expanded="mobileMenuOpen"
            aria-controls="admin-mobile-nav"
            :aria-label="mobileMenuOpen ? t('nav.closeMenu') : t('nav.openMenu')"
            @click="mobileMenuOpen = !mobileMenuOpen"
          >
            <AppIcon :name="mobileMenuOpen ? 'close' : 'menu'" class="h-5 w-5" />
          </button>
        </div>
      </div>

      <div v-if="mobileMenuOpen" id="admin-mobile-nav" class="border-t border-slate-200 bg-white md:hidden">
        <nav class="mx-auto max-w-7xl space-y-1 px-4 py-3 sm:px-6" :aria-label="t('nav.mainMobile')">
          <RouterLink
            v-for="item in navItems"
            :key="item.name"
            :to="{ name: item.name }"
            class="flex items-center gap-3 rounded-lg px-3 py-2.5 text-sm font-medium text-slate-700 transition hover:bg-slate-100"
            active-class="bg-blue-50 text-blue-700"
            @click="mobileMenuOpen = false"
          >
            <AppIcon :name="item.icon" class="h-4 w-4" />
            {{ t(item.labelKey) }}
          </RouterLink>
          <button
            type="button"
            class="flex w-full items-center gap-3 rounded-lg px-3 py-2.5 text-left text-sm font-medium text-slate-700 transition hover:bg-slate-100"
            @click="signOut"
          >
            <AppIcon name="logOut" class="h-4 w-4" />
            {{ t('nav.logout') }}
          </button>
        </nav>
      </div>
    </header>

    <main class="mx-auto w-full max-w-7xl flex-1 px-4 py-8 sm:px-6 lg:px-8">
      <RouterView />
    </main>

    <footer class="border-t border-slate-200 bg-white">
      <p class="mx-auto max-w-7xl px-4 py-4 text-xs text-slate-500 sm:px-6 lg:px-8">
        {{ t('app.footer', { name: t('app.name') }) }}
      </p>
    </footer>
  </div>
</template>
