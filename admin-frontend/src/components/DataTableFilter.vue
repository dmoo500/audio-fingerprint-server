<script setup lang="ts">
import { Filter } from "@lucide/vue";

defineProps<{ fields: string[]; active: boolean }>();
const emit = defineEmits<{ apply: []; clear: [] }>();
const field = defineModel<string>("field", { required: true });
const operator = defineModel<string>("operator", { required: true });
const value = defineModel<string>("value", { required: true });
</script>

<template>
  <details class="filter table-disclosure">
    <summary>
      <Filter :size="16" aria-hidden="true" />
      Filter{{ active ? " (active)" : "" }}
    </summary>
    <form class="actions" @submit.prevent="emit('apply')">
      <label
        >Field
        <select v-model="field" required>
          <option value="">Select field</option>
          <option v-for="name in fields" :key="name" :value="name">
            {{ name }}
          </option>
        </select></label
      >
      <label
        >Operator
        <select v-model="operator">
          <option
            v-for="op in [
              'contains',
              'not_contains',
              'eq',
              'neq',
              'startswith',
              'not_startswith',
              'endswith',
              'not_endswith',
              'is_null',
              'is_not_null',
            ]"
            :key="op"
            :value="op"
          >
            {{ op }}
          </option>
        </select></label
      >
      <label v-if="!['is_null', 'is_not_null'].includes(operator)"
        >Value <input v-model="value" maxlength="200"
      /></label>
      <button>Apply filter</button
      ><button type="button" class="secondary" @click="emit('clear')">
        Clear filter
      </button>
    </form>
  </details>
</template>
