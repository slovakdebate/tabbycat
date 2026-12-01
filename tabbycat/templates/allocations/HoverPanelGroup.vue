<script setup>
import AdjudicatorStatusBadges from '../components/AdjudicatorStatusBadges.vue'
defineProps({ groups: Array })
</script>

<template>
  <div class="btn-toolbar flex-nowrap">
    <template v-if="groups !== null && groups.length > 0">
      <div
        v-for="group in groups"
        class="btn-group btn-group-sm mr-2"
      >
        <button
          v-for="item in group"
          :class="['btn', item.css, {'d-inline-flex align-items-center': item.is_online || item.assessor_level != null}]"
        >
          <span class="text-truncate">{{ item.title }}</span>
          <adjudicator-status-badges
            class="flex-shrink-0"
            :online="item.is_online"
            :assessor-level="item.assessor_level"
          />
        </button>
      </div>
    </template>
  </div>
</template>
