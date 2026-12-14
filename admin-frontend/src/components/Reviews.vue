<script setup lang="ts">
import { ChevronDown } from "@lucide/vue";
import { nextTick, onMounted, ref } from "vue";
import { api, errorMessage } from "../api";
import { useToast } from "../composables/useToast";

type Candidate = {
  id: string;
  title?: string;
  artists?: string | string[];
  length?: number | null;
  disambiguation?: string;
  earliest_album?: { title: string; date: string };
  albums?: string | string[];
  other_releases?: {
    title: string;
    type: "single" | "compilation" | "other" | "unknown";
  }[];
};
type Review = {
  submission_id: string;
  title?: string;
  metadata?: {
    artists?: string | string[];
    album?: string | null;
    album_barcode?: string | null;
    release_mbid?: string | null;
    release_group_mbid?: string | null;
    recording_mbid?: string | null;
    isrc?: string | null;
    duration?: number | null;
    disc_number?: number | null;
    track_number?: number | null;
  };
  candidates: Candidate[];
};
const items = ref<Review[]>([]);
const skip = ref(0);
const requestedOffset = ref(0);
const hasMore = ref(false);
const choices = ref<Record<string, string>>({});
const expanded = ref<Record<string, boolean>>({});
const busy = ref(false);
const loadError = ref("");
const fallback = ref<Record<string, boolean>>({});
const notify = useToast();
function text(value?: string | string[]) {
  return Array.isArray(value) ? value.join(", ") : value || "";
}
function track(item: Review) {
  return [item.title, text(item.metadata?.artists)].filter(Boolean).join(" - ");
}
function duration(length: number) {
  const seconds = Math.floor(length);
  const part = (n: number) => String(n).padStart(2, "0");
  return `${seconds >= 3600 ? `${part(Math.floor(seconds / 3600))}:` : ""}${part(Math.floor(seconds / 60) % 60)}:${part(seconds % 60)}`;
}
async function copy(item: Review, event: Event) {
  const container = (event.currentTarget as HTMLElement).closest(
    "[data-copy-track]",
  );
  try {
    if (!navigator.clipboard) throw new Error("Clipboard unavailable");
    await navigator.clipboard.writeText(track(item));
    fallback.value[item.submission_id] = false;
    notify("Title and artist copied.");
  } catch {
    fallback.value[item.submission_id] = true;
    await nextTick();
    const input = container?.querySelector("input");
    input?.focus();
    input?.select();
  }
}
async function load(offset = skip.value) {
  requestedOffset.value = offset;
  busy.value = true;
  loadError.value = "";
  try {
    const data = await api<{ items: Review[]; has_more: boolean }>(
      `/reviews?skip=${offset}`,
    );
    items.value = data.items;
    skip.value = offset;
    hasMore.value = data.has_more;
    choices.value = {};
  } catch (e) {
    loadError.value = errorMessage(e);
  } finally {
    busy.value = false;
  }
}
async function select(item: Review) {
  const selected = choices.value[item.submission_id];
  if (!selected || busy.value || loadError.value) return;
  busy.value = true;
  try {
    await api("/reviews", {
      submission_id: item.submission_id,
      selected_mbid: selected,
    });
    notify("Recording selected and submission queued.");
    await load();
  } catch (e) {
    notify(errorMessage(e), "error");
  } finally {
    busy.value = false;
  }
}
async function remove(item: Review) {
  if (busy.value || loadError.value) return;
  if (
    !window.confirm(
      `Permanently delete the submission for ${track(item) || "this review"}? Acoustic references and landmarks are retained.`,
    )
  )
    return;
  busy.value = true;
  try {
    await api("/reviews/delete", {
      submission_id: item.submission_id,
      confirmed: true,
    });
    notify("Submission deleted.");
    await load();
    if (!loadError.value && !items.value.length && skip.value > 0) {
      await load(Math.max(0, skip.value - 50));
    }
  } catch (e) {
    notify(errorMessage(e), "error");
  } finally {
    busy.value = false;
  }
}
function page(delta: number) {
  void load(Math.max(0, skip.value + delta));
}
onMounted(() => {
  void load();
});
</script>

<template>
  <h1>MusicBrainz reviews</h1>
  <p>
    Choose the correct recording for a pending submission. Saving queues the
    submission for the worker; this page does not contact MusicBrainz.
  </p>
  <p class="muted">
    The earliest dated official album in the available results is a hint, not
    proof that the recording matches.
  </p>
  <div v-if="loadError" class="alert error" role="alert">
    {{ loadError }}
    <button :disabled="busy" @click="load(requestedOffset)">
      Retry loading reviews
    </button>
  </div>
  <p v-if="!items.length && !busy && !loadError" class="card">
    No pending MusicBrainz candidate reviews.
  </p>
  <section v-for="item in items" :key="item.submission_id" class="card">
    <div data-copy-track>
      <div class="review-heading">
        <h2>
          <button
            class="review-toggle"
            type="button"
            :aria-expanded="!!expanded[item.submission_id]"
            :aria-controls="`review-${item.submission_id}`"
            @click="
              expanded[item.submission_id] = !expanded[item.submission_id]
            "
          >
            <ChevronDown :size="18" aria-hidden="true" />
            <span>
              {{ item.title || "Untitled submission" }} —
              {{ text(item.metadata?.artists) || "Unknown artist" }}
            </span>
          </button>
        </h2>
        <button
          v-if="track(item)"
          class="secondary small"
          type="button"
          :aria-label="`Copy title and artist: ${track(item)}`"
          @click="copy(item, $event)"
        >
          Copy
        </button>
      </div>
      <input
        v-if="fallback[item.submission_id]"
        :value="track(item)"
        readonly
        aria-label="Title and artist to copy"
        :aria-describedby="`copy-hint-${item.submission_id}`"
      />
      <small
        v-if="fallback[item.submission_id]"
        :id="`copy-hint-${item.submission_id}`"
      >
        Could not copy automatically. Press Ctrl+C or Command+C.
      </small>
    </div>
    <div
      v-show="expanded[item.submission_id]"
      :id="`review-${item.submission_id}`"
    >
      <div class="review-submitted">
        <h3>Submitted metadata</h3>
        <dl class="review-metadata">
          <div>
            <dt>Artist</dt>
            <dd>{{ text(item.metadata?.artists) || "Not supplied" }}</dd>
          </div>
          <div>
            <dt>Album</dt>
            <dd>{{ item.metadata?.album || "Not supplied" }}</dd>
          </div>
          <div>
            <dt>Album barcode</dt>
            <dd>
              <code v-if="item.metadata?.album_barcode">{{
                item.metadata.album_barcode
              }}</code>
              <span v-else>Not supplied</span>
            </dd>
          </div>
          <div>
            <dt>Release MBID</dt>
            <dd>
              <code v-if="item.metadata?.release_mbid">{{
                item.metadata.release_mbid
              }}</code>
              <span v-else>Not supplied</span>
            </dd>
          </div>
          <div>
            <dt>Release group MBID</dt>
            <dd>
              <code v-if="item.metadata?.release_group_mbid">{{
                item.metadata.release_group_mbid
              }}</code>
              <span v-else>Not supplied</span>
            </dd>
          </div>
          <div v-if="item.metadata?.isrc">
            <dt>ISRC</dt>
            <dd>
              <code>{{ item.metadata.isrc }}</code>
            </dd>
          </div>
          <div v-if="item.metadata?.recording_mbid">
            <dt>Recording MBID</dt>
            <dd>
              <code>{{ item.metadata.recording_mbid }}</code>
            </dd>
          </div>
          <div v-if="item.metadata?.duration != null">
            <dt>Duration</dt>
            <dd>{{ duration(item.metadata.duration) }}</dd>
          </div>
        </dl>
        <p
          v-if="item.metadata?.disc_number || item.metadata?.track_number"
          class="muted"
        >
          Submitted position<span v-if="item.metadata.album">
            on {{ item.metadata.album }}</span
          >:<span v-if="item.metadata.disc_number">
            disc {{ item.metadata.disc_number }}</span
          ><span v-if="item.metadata.track_number">
            {{ item.metadata.disc_number ? "·" : "" }} track
            {{ item.metadata.track_number }}</span
          >. Numbering can differ between sources.
        </p>
        <p class="muted review-submission-id">
          Submission <code>{{ item.submission_id }}</code>
        </p>
      </div>
      <form @submit.prevent="select(item)">
        <h3>MusicBrainz candidates</h3>
        <div
          v-for="candidate in item.candidates"
          :key="candidate.id"
          class="candidate"
        >
          <label
            ><input
              v-model="choices[item.submission_id]"
              type="radio"
              :name="item.submission_id"
              :value="candidate.id"
              required
            />
            <span
              ><strong>{{ candidate.title || "Untitled recording" }}</strong
              ><br />{{ text(candidate.artists) || "Unknown artist"
              }}<br />Recording MBID: <code>{{ candidate.id }}</code
              ><span v-if="candidate.length != null">
                · Length: {{ duration(candidate.length / 1000) }}</span
              ><span v-if="candidate.disambiguation">
                · {{ candidate.disambiguation }}</span
              ><span v-if="candidate.earliest_album"
                ><br />Earliest known official album:
                <strong>{{ candidate.earliest_album.title }}</strong> ({{
                  candidate.earliest_album.date
                }})</span
              ></span
            >
          </label>
          <details v-if="candidate.albums?.length">
            <summary>
              Show album credits ({{
                Array.isArray(candidate.albums) ? candidate.albums.length : 1
              }})
            </summary>
            {{ text(candidate.albums) }}
          </details>
          <details v-if="candidate.other_releases?.length">
            <summary>
              Show other releases ({{ candidate.other_releases.length }})
            </summary>
            <ul>
              <li
                v-for="release in candidate.other_releases"
                :key="`${release.type}:${release.title}`"
              >
                {{ release.title }} —
                {{ release.type === "unknown" ? "type unknown" : release.type }}
              </li>
            </ul>
          </details>
        </div>
        <p v-if="!item.candidates.length">No candidates are available.</p>
        <button v-else :disabled="busy || !!loadError">
          Select recording and queue submission
        </button>
      </form>
      <div class="actions">
        <button
          class="danger"
          type="button"
          :disabled="busy || !!loadError"
          @click="remove(item)"
        >
          Delete submission
        </button>
      </div>
    </div>
  </section>
  <nav v-if="skip || hasMore" class="pagination" aria-label="Review pages">
    <button class="secondary" :disabled="skip === 0 || busy" @click="page(-50)">
      Previous reviews</button
    ><button class="secondary" :disabled="!hasMore || busy" @click="page(50)">
      Next reviews
    </button>
  </nav>
</template>
