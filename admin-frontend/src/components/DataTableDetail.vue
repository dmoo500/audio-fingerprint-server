<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, toRaw } from "vue";
import { api, display, errorMessage, type Row } from "../api";
import type { TableResult } from "../composables/useDataTableList";
import { useSubmissionActions } from "../composables/useSubmissionActions";
import type { SubmissionNavigation } from "../submissionNavigation";
import ReferenceArtwork from "./ReferenceArtwork.vue";

const props = defineProps<{
  dataset: string;
  id: string;
  title: string;
  submissionNavigation?: SubmissionNavigation | null;
}>();
const emit = defineEmits<{
  navigate: [path: string];
  browse: [path: string, context: SubmissionNavigation];
}>();
const detail = ref<Row | null>(null);
const status = ref("Loading table…");
const failed = ref(false);
const busy = ref(false);
const navigating = ref(false);
const navigationError = ref("");
const neighborRequest = new AbortController();
const context = computed(() =>
  props.submissionNavigation?.dataset === props.dataset
    ? props.submissionNavigation
    : undefined,
);
const detailIndex = computed(() => context.value?.ids.indexOf(props.id) ?? -1);
const position = computed(() =>
  context.value && detailIndex.value >= 0
    ? context.value.offset + detailIndex.value
    : -1,
);
const backPath = computed(
  () => context.value?.listPath ?? `/admin/${props.dataset}/list`,
);

function backToList() {
  if (context.value) emit("browse", backPath.value, toRaw(context.value));
  else emit("navigate", backPath.value);
}

async function loadDetail() {
  try {
    detail.value = await api<Row>(
      `/tables/${props.dataset}/${encodeURIComponent(props.id)}`,
    );
    status.value = "";
  } catch (e) {
    status.value = errorMessage(e);
    failed.value = true;
  }
}

async function openNeighbor(direction: -1 | 1) {
  const current = context.value;
  const target = position.value + direction;
  if (
    !current ||
    position.value < 0 ||
    target < 0 ||
    target >= current.total ||
    navigating.value ||
    busy.value
  )
    return;
  navigationError.value = "";
  const nearby = current.ids[detailIndex.value + direction];
  if (nearby !== undefined) {
    emit(
      "browse",
      `/admin/${props.dataset}/detail/${encodeURIComponent(nearby)}`,
      toRaw(current),
    );
    return;
  }
  const offset = Math.min(target, position.value);
  const params = new URLSearchParams(current.query);
  params.set("skip", String(offset));
  params.set("limit", "2");
  navigating.value = true;
  try {
    const data = await api<TableResult>(
      `/tables/${props.dataset}?${params}`,
      undefined,
      neighborRequest.signal,
    );
    const ids = data.items.map((row) => String(row.id));
    const id = ids[target - offset];
    if (ids[position.value - offset] !== props.id || !id) {
      navigationError.value =
        "The list changed. Return to the list to continue.";
      return;
    }
    emit("browse", `/admin/${props.dataset}/detail/${encodeURIComponent(id)}`, {
      ...toRaw(current),
      offset,
      ids,
      total: data.total,
    });
  } catch (error) {
    if (!neighborRequest.signal.aborted)
      navigationError.value = `Could not load adjacent entry: ${errorMessage(error)}`;
  } finally {
    navigating.value = false;
  }
}

const action = useSubmissionActions(
  props,
  { busy, failed, status },
  (operation) => (operation === "delete" ? backToList() : loadDetail()),
);
onMounted(() => void loadDetail());
onUnmounted(() => neighborRequest.abort());
</script>

<template>
  <p v-if="status" :class="failed ? 'alert error' : 'muted'" role="status">
    {{ status }}
  </p>
  <nav class="actions" aria-label="Detail navigation">
    <a :href="backPath" @click.exact.prevent="backToList"
      >← Back to {{ title }}</a
    >
    <template v-if="context && position >= 0">
      <button
        type="button"
        class="secondary"
        :disabled="position === 0 || busy || navigating"
        @click="openNeighbor(-1)"
      >
        Previous
      </button>
      <span>{{ position + 1 }} / {{ context.total }}</span>
      <button
        type="button"
        class="secondary"
        :disabled="
          position + 1 >= context.total ||
          busy ||
          navigating ||
          position + 1 > 1_000_000
        "
        @click="openNeighbor(1)"
      >
        Next
      </button>
    </template>
  </nav>
  <p v-if="navigationError" class="alert error" role="alert">
    {{ navigationError }}
  </p>
  <div v-if="detail" class="card">
    <ReferenceArtwork
      v-if="dataset === 'references' && Number(detail.publication_ready) === 1"
      :key="id"
      :reference="id"
    />
    <img
      v-else-if="typeof detail.artwork_url === 'string'"
      class="detail-cover"
      :src="detail.artwork_url"
      alt="Album cover"
      width="120"
      height="120"
      referrerpolicy="no-referrer"
    />
    <dl class="details">
      <template v-for="(value, field) in detail" :key="field">
        <template v-if="field !== 'artwork_url'">
          <dt>{{ field }}</dt>
          <dd>
            <pre>{{ display(value, String(field)) }}</pre>
          </dd>
        </template>
      </template>
    </dl>
    <div v-if="dataset !== 'references'" class="actions">
      <button class="secondary" :disabled="busy" @click="action('retry', [id])">
        Retry submission
      </button>
      <button class="danger" :disabled="busy" @click="action('delete', [id])">
        Delete submission
      </button>
    </div>
  </div>
</template>
