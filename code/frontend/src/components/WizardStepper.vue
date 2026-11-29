<script setup lang="ts">
/**
 * The wizard's three-step progress bar: numbered markers joined by a line,
 * with a caption under each marker.
 *
 * Presentational: it renders whatever steps it is given, marks the active one
 * and links to the steps that can actually be visited. Which steps are reachable
 * is the caller's business, because that depends on the flow's state (there is
 * no project to upload to until step 1 has run), not on the stepper.
 *
 * A step that cannot be visited yet renders as a plain `<span>` rather than a
 * link with a no-op handler: an inactive control should not be focusable.
 */

import { computed } from 'vue'
import { RouterLink, type RouteLocationRaw } from 'vue-router'

import AppIcon from '@/components/AppIcon.vue'

interface WizardStep {
  /** Caption under the marker, e.g. "Крок 1". */
  stepLabel: string
  /** Name of the step, e.g. "Деталі". */
  label: string
}

const props = defineProps<{
  steps: readonly WizardStep[]
  activeIndex: number
  /** Target route for a step, or `null` when the flow cannot reach it yet. */
  linkFor: (index: number) => RouteLocationRaw | null
  /**
   * Accessible name for the list, already translated by the caller - this
   * component has no i18n of its own (see the docstring).
   */
  ariaLabel: string
}>()

type StepState = 'done' | 'current' | 'upcoming'

const items = computed(() =>
  props.steps.map((step, index) => ({
    ...step,
    index,
    to: props.linkFor(index),
    state: (index === props.activeIndex
      ? 'current'
      : index < props.activeIndex
        ? 'done'
        : 'upcoming') as StepState,
  })),
)

const CIRCLE: Record<StepState, string> = {
  current: 'bg-blue-600 text-white ring-4 ring-blue-100',
  done: 'bg-emerald-600 text-white',
  upcoming: 'bg-white text-slate-500 ring-1 ring-slate-300 ring-inset',
}
</script>

<template>
  <ol class="grid items-start" :style="{ gridTemplateColumns: `repeat(${items.length}, minmax(0, 1fr))` }" :aria-label="ariaLabel">
    <li
      v-for="(item, position) in items"
      :key="item.label"
      class="relative flex min-w-0 flex-col items-center"
    >
      <!-- The connector runs from this marker's centre to the next marker's centre. -->
      <span
        v-if="position < items.length - 1"
        aria-hidden="true"
        class="absolute left-1/2 top-4 h-0.5 w-full"
        :class="item.state === 'done' ? 'bg-emerald-500' : 'bg-slate-200'"
      />
      <component
        :is="item.to ? RouterLink : 'span'"
        v-bind="item.to ? { to: item.to } : {}"
        class="relative z-10 flex flex-col items-center gap-2 rounded-lg px-2 focus-visible:outline-2 focus-visible:outline-blue-500"
        :class="item.to ? 'cursor-pointer' : 'cursor-default'"
        :aria-current="item.state === 'current' ? 'step' : undefined"
      >
        <span
          class="inline-flex h-8 w-8 items-center justify-center rounded-full text-sm font-semibold"
          :class="CIRCLE[item.state]"
        >
          <AppIcon v-if="item.state === 'done'" name="check" class="h-4 w-4" />
          <template v-else>{{ item.index + 1 }}</template>
        </span>
        <span class="text-center">
          <span
            class="block text-xs font-medium"
            :class="item.state === 'upcoming' ? 'text-slate-500' : 'text-slate-700'"
          >
            {{ item.stepLabel }}
          </span>
          <span
            class="block text-sm font-semibold"
            :class="item.state === 'current' ? 'text-blue-700' : item.state === 'done' ? 'text-slate-900' : 'text-slate-500'"
          >
            {{ item.label }}
          </span>
        </span>
      </component>
    </li>
  </ol>
</template>
