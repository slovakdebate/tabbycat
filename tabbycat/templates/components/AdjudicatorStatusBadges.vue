<script setup>
// Online and assessor status shown together on allocation screens. When an
// adjudicator has both, the two badges join into one segmented pill so the
// tile does not grow two separate chips.
import { computed } from 'vue'
import { useDjangoI18n } from '../composables/useDjangoI18n.js'

const props = defineProps({
  online: { type: Boolean, default: false },
  assessorLevel: { type: Number, default: null },
})
const { gettext, pgettext, tct } = useDjangoI18n()

const isAssessor = computed(() => props.assessorLevel !== null && props.assessorLevel !== undefined)
// 3.0 -> "3", 2.5 -> "2.5"
const level = computed(() => (isAssessor.value ? String(Number(props.assessorLevel)) : ''))
const assessorTitle = computed(() => tct(
  'Assessor: gives feedback on adjudicators with a base score below %s',
  [level.value],
))
</script>

<template>
  <span
    v-if="online || isAssessor"
    class="adj-status-badges"
  >
    <span
      v-if="online"
      class="badge online-status"
      :title="gettext('Participating remotely')"
      :aria-label="gettext('Online adjudicator: participating remotely')"
    >{{ gettext('Online') }}</span>
    <span
      v-if="isAssessor"
      class="badge assessor-status"
      :title="assessorTitle"
      :aria-label="assessorTitle"
    >{{ pgettext('assessor badge', 'A') }}&#8239;{{ level }}</span>
  </span>
</template>
