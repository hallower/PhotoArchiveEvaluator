// 백엔드 API 래퍼. 세션 쿠키는 자동(same-origin proxy 또는 동일 도메인 prod 배포).

export interface AuthStatus {
  authenticated: boolean;
  setup_required: boolean;
}

export interface PhotoSummary {
  type?: "photo";
  id: number;
  sha256: string;
  taken_at: string | null;
  camera_make: string | null;
  camera_model: string | null;
  lens_model: string | null;
  iso: number | null;
  aperture: number | null;
  shutter: string | null;
  focal_mm: number | null;
  gps_lat: number | null;
  gps_lon: number | null;
  width: number | null;
  height: number | null;
  size_bytes: number;
  score: number | null;
  raw_score: number | null;
  eval_model_id: string | null;
  prompt_score: number | null;
  prompt_raw: number | null;
  documentary_score: number | null;
  documentary_raw: number | null;
  user_score: number | null;
  similarity?: number; // 시맨틱 검색 결과일 때만: 검색어와의 cosine 유사도
  final_score: number | null;
  advanced_review_count?: number;
  thumb_url: string;
}

export interface AppSettings {
  eval_prompt: string;
  default_eval_prompt: string;
  documentary_prompt: string;
  default_documentary_prompt: string;
  library_min_score: number;
  default_library_min_score: number;
  scan_local_paths: string[];
  scan_dsm_paths: string[];
  eval_max_workers: number;
  default_eval_max_workers: number;
  max_allowed_workers: number;
  external_allow_send: boolean;
  external_strip_exif: boolean;
  external_default_model: string;
  default_external_model: string;
  default_advanced_prompt: string;
  configured_api_providers: string[];
  backup_auto_days: number; // 0이면 자동 백업 끔
}

export interface AdvancedReview {
  id: number;
  model_id: string;
  prompt: string;
  response: string;
  cost_usd: number | null;
  tokens_in: number | null;
  tokens_out: number | null;
  user_note: string | null;
  created_at: string;
}

export interface ExternalModel {
  id: string;
  provider: string;
  input_price_per_million: number;
  output_price_per_million: number;
}

export interface ContestSummary {
  id: number;
  name: string;
  info_text: string | null;
  themes: string[];
  created_at: string | null;
  updated_at: string | null;
}

export interface ContestMatch {
  theme: string;
  photos: {
    photo_id: number;
    similarity: number;
    taken_at: string | null;
    camera_model: string | null;
    thumb_url: string;
  }[];
}

export interface ContestMatches {
  contest: ContestSummary;
  matches: ContestMatch[];
  note?: string;
}

export interface ClusterItem {
  type: "cluster";
  cluster_id: number;
  count: number;
  members: PhotoSummary[];
}

export type LibraryItem = PhotoSummary | ClusterItem;

export interface PhotoListResponse {
  items: LibraryItem[];
  total: number;
  limit: number;
  offset: number;
  clustered?: boolean;
}

export interface EvaluationDetail {
  id: number;
  model_id: string;
  model_version: string;
  ai_score: number | null;
  raw_score: number | null;
  confidence: number | null;
  caption: string | null;
  created_at: string;
}

export interface PhotoPathEntry {
  id: number;
  nas_id: string;
  path: string;
  size_bytes: number;
  last_seen_at: string;
}

export interface PhotoDetail extends PhotoSummary {
  phash: string | null;
  state: string;
  first_seen_at: string;
  last_seen_at: string;
  paths: PhotoPathEntry[];
  evaluations: EvaluationDetail[];
  user_note: string | null;
  tags: { name: string; confidence: number }[];
}

export interface PortfolioSummary {
  id: number;
  name: string;
  description: string | null;
  count: number;
  preview_photo_id: number | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface PortfolioItem {
  photo_id: number;
  taken_at: string | null;
  camera_model: string | null;
  added_at: string | null;
  note: string | null;
  thumb_url: string;
}

export interface PortfolioDetail {
  id: number;
  name: string;
  description: string | null;
  created_at: string | null;
  updated_at: string | null;
  items: PortfolioItem[];
}

export interface BackupRecord {
  id: number;
  state: string;
  started_at: string | null;
  finished_at: string | null;
  nas_path: string | null;
  size_bytes: number | null;
  photo_count: number | null;
  error: string | null;
}

export interface QueueCounts {
  pending: number;
  in_progress: number;
  done: number;
  failed: number; // 실패했거나 누락돼 아직 평가가 없는 사진 수
  paused_reason: string | null;
}

export interface ScanJob {
  id: number;
  state: string;
  started_at: string | null;
  finished_at: string | null;
  discovered: number;
  new_photos: number;
  changed: number;
  skipped: number;
  error: string | null;
  folders?: string; // JSON: [{kind: "dsm" | "local" | "relocate", path}]
}

// 로그인 세션이 만료되면(401) 앱을 로그인 화면으로 돌려보낸다. App이 등록한다.
let unauthorizedHandler: (() => void) | null = null;
export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const init: RequestInit = {
    method,
    credentials: "same-origin",
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  };
  const res = await fetch(path, init);
  if (res.status === 401 && !path.startsWith("/api/auth/")) {
    unauthorizedHandler?.();
  }
  if (!res.ok) {
    const detail = await res.text();
    throw new ApiError(res.status, detail);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

export class ApiError extends Error {
  constructor(public status: number, public detail: string) {
    super(`API ${status}: ${detail}`);
  }
}

export const api = {
  auth: {
    status: () => request<AuthStatus>("GET", "/api/auth/status"),
    setup: (password: string) => request<void>("POST", "/api/auth/setup", { password }),
    login: (password: string) => request<{ ok: true }>("POST", "/api/auth/login", { password }),
    logout: () => request<{ ok: true }>("POST", "/api/auth/logout"),
    changePassword: (current: string, next: string) =>
      request<void>("POST", "/api/auth/change-password", { current, new: next }),
  },
  photos: {
    list: (params: {
      limit?: number;
      offset?: number;
      min_score?: number | null;
      sort?: string;
      camera?: string;
      q?: string;
      has_advanced?: boolean | null;
      cluster?: boolean;
      cluster_distance?: number;
    }) => {
      const qs = new URLSearchParams();
      if (params.limit !== undefined) qs.set("limit", String(params.limit));
      if (params.offset !== undefined) qs.set("offset", String(params.offset));
      if (params.min_score !== undefined && params.min_score !== null)
        qs.set("min_score", String(params.min_score));
      if (params.sort) qs.set("sort", params.sort);
      if (params.camera) qs.set("camera", params.camera);
      if (params.q) qs.set("q", params.q);
      if (params.has_advanced !== undefined && params.has_advanced !== null)
        qs.set("has_advanced", params.has_advanced ? "true" : "false");
      if (params.cluster) qs.set("cluster", "true");
      if (params.cluster_distance !== undefined)
        qs.set("cluster_distance", String(params.cluster_distance));
      return request<PhotoListResponse>("GET", `/api/photos?${qs.toString()}`);
    },
    detail: (id: number) => request<PhotoDetail>("GET", `/api/photos/${id}`),
    bulkDelete: (ids: number[]) =>
      request<{ deleted: number }>("DELETE", "/api/photos", { ids }),
    deletePaths: (photo_id: number, path_ids: number[]) =>
      request<{ deleted: number; remaining_paths: number }>(
        "DELETE",
        `/api/photos/${photo_id}/paths`,
        { path_ids },
      ),
    setUserScore: (id: number, score: number, note?: string) =>
      request<void>("PUT", `/api/photos/${id}/score`, { score, note: note ?? null }),
    clearUserScore: (id: number) =>
      request<void>("DELETE", `/api/photos/${id}/score`),
    similar: (id: number, limit = 20) =>
      request<{
        items: { id: number; hamming: number; taken_at: string | null; camera_model: string | null; thumb_url: string }[];
        total: number;
      }>("GET", `/api/photos/${id}/similar?limit=${limit}`),
    scoreDistribution: (bins = 20) =>
      request<{
        bins: number;
        edges: number[];
        counts: number[];
        total: number;
        unscored: number;
        min: number | null;
        max: number | null;
        mean: number | null;
      }>("GET", `/api/photos/score-distribution?bins=${bins}`),
    search: (q: string, limit = 50) =>
      request<{
        items: {
          id: number;
          similarity: number;
          taken_at: string | null;
          camera_model: string | null;
          width: number | null;
          height: number | null;
          thumb_url: string;
        }[];
        total: number;
        query: string;
      }>(
        "GET",
        `/api/photos/search?q=${encodeURIComponent(q)}&limit=${limit}`,
      ),
  },
  scan: {
    local: (folder: string) =>
      request<{ folder: string; queued: boolean }>("POST", "/api/scan/local", { folder }),
    dsm: (folder: string) =>
      request<{ folder: string; queued: boolean; nas_id: string }>(
        "POST",
        "/api/scan/dsm",
        { folder },
      ),
    jobs: (params: { state?: string; limit?: number } = {}) => {
      const qs = new URLSearchParams();
      if (params.state) qs.set("state", params.state);
      qs.set("limit", String(params.limit ?? 30));
      return request<ScanJob[]>("GET", `/api/scan/jobs?${qs.toString()}`);
    },
    retryJob: (id: number) =>
      request<{ queued: boolean; started: number }>("POST", `/api/scan/jobs/${id}/retry`),
    deleteJob: (id: number) =>
      request<void>("DELETE", `/api/scan/jobs/${id}`),
    bulkDeleteJobs: (state?: string, ids?: number[]) =>
      request<{ deleted: number }>("DELETE", "/api/scan/jobs", {
        state: state ?? null,
        ids: ids ?? null,
      }),
    retryFailed: () =>
      request<{ queued: boolean; retried_jobs: number; started_scans: number }>(
        "POST",
        "/api/scan/retry-failed",
      ),
    // NAS 공유 폴더 루트 전체 재스캔 — 옮겨진 원본의 새 경로를 찾는다.
    rescanNas: () =>
      request<{ started: string[]; already_running: string[]; job_ids: number[] }>(
        "POST",
        "/api/scan/rescan-nas",
      ),
    job: (id: number) => request<ScanJob>("GET", `/api/scan/jobs/${id}`),
  },
  portfolios: {
    list: () => request<PortfolioSummary[]>("GET", "/api/portfolios"),
    create: (name: string, description?: string, photo_ids?: number[]) =>
      request<{ id: number }>("POST", "/api/portfolios", {
        name,
        description: description ?? null,
        photo_ids: photo_ids ?? [],
      }),
    detail: (id: number) =>
      request<PortfolioDetail>("GET", `/api/portfolios/${id}`),
    update: (id: number, patch: { name?: string; description?: string }) =>
      request<{ id: number }>("PUT", `/api/portfolios/${id}`, patch),
    remove: (id: number) =>
      request<void>("DELETE", `/api/portfolios/${id}`),
    addItems: (id: number, photo_ids: number[]) =>
      request<{ added: number }>("POST", `/api/portfolios/${id}/items`, { photo_ids }),
    removeItems: (id: number, photo_ids: number[]) =>
      request<{ removed: number }>("DELETE", `/api/portfolios/${id}/items`, { photo_ids }),
  },
  contests: {
    list: () => request<ContestSummary[]>("GET", "/api/contests"),
    get: (id: number) => request<ContestSummary>("GET", `/api/contests/${id}`),
    create: (name: string, info_text: string | null, themes: string[]) =>
      request<ContestSummary>("POST", "/api/contests", {
        name,
        info_text,
        themes,
      }),
    update: (id: number, patch: Partial<{ name: string; info_text: string; themes: string[] }>) =>
      request<ContestSummary>("PUT", `/api/contests/${id}`, patch),
    remove: (id: number) => request<void>("DELETE", `/api/contests/${id}`),
    matches: (id: number, top_n = 10) =>
      request<ContestMatches>("GET", `/api/contests/${id}/matches?top_n=${top_n}`),
    analyze: (info_text: string) =>
      request<{ themes: string[]; model: string; tokens_in: number; tokens_out: number }>(
        "POST",
        "/api/contests/analyze",
        { info_text },
      ),
    makePortfolio: (id: number, name: string, photo_ids: number[]) =>
      request<{ portfolio_id: number; name: string }>(
        "POST",
        `/api/contests/${id}/portfolio`,
        { name, photo_ids },
      ),
  },
  advanced: {
    review: (photo_id: number, prompt?: string, model?: string) =>
      request<AdvancedReview>(
        "POST",
        `/api/photos/${photo_id}/advanced-review`,
        {
          prompt: prompt ?? null,
          model: model ?? null,
        },
      ),
    listReviews: (photo_id: number) =>
      request<AdvancedReview[]>("GET", `/api/photos/${photo_id}/advanced-reviews`),
    deleteReview: (id: number) =>
      request<void>("DELETE", `/api/advanced-reviews/${id}`),
    costPreview: (photo_id: number, model?: string) => {
      const qs = new URLSearchParams();
      qs.set("photo_id", String(photo_id));
      if (model) qs.set("model", model);
      return request<{
        model: string;
        cost_usd_estimate: number;
        image_width: number;
        image_height: number;
      }>("GET", `/api/advanced/cost-preview?${qs.toString()}`);
    },
    models: () =>
      request<{ models: ExternalModel[] }>("GET", "/api/advanced/models"),
    translate: (text: string, target_lang: string = "Korean") =>
      request<{
        translated: string;
        model: string;
        tokens_in: number | null;
        tokens_out: number | null;
        cost_usd: number;
      }>("POST", "/api/advanced/translate", { text, target_lang }),
    listPersonas: () =>
      request<{
        personas: { id: string; name: string; description: string }[];
      }>("GET", "/api/advanced/panel-personas"),
    documentaryPanel: (
      photo_id: number,
      photographers?: string[] | null,
      model?: string | null,
    ) =>
      request<{
        results: {
          id?: number;
          persona_id: string;
          persona_name?: string;
          model_id?: string;
          score?: number | null;
          response?: string;
          cost_usd?: number | null;
          tokens_in?: number | null;
          tokens_out?: number | null;
          created_at?: string;
          error?: string;
        }[];
      }>("POST", `/api/photos/${photo_id}/documentary-panel`, {
        photographers: photographers ?? null,
        model: model ?? null,
      }),
  },
  backup: {
    trigger: () =>
      request<{ queued: boolean; id: number }>("POST", "/api/backup"),
    list: () => request<BackupRecord[]>("GET", "/api/backup"),
  },
  settings: {
    get: () => request<AppSettings>("GET", "/api/settings"),
    scannedPaths: () =>
      request<{
        local: { nas_id: string; path: string; photo_count: number }[];
        dsm: { nas_id: string; path: string; photo_count: number }[];
      }>("GET", "/api/settings/scanned-paths"),
    put: (patch: Partial<{
      eval_prompt: string;
      documentary_prompt: string;
      library_min_score: number;
      scan_local_paths: string[];
      scan_dsm_paths: string[];
      eval_max_workers: number;
      external_allow_send: boolean;
      external_strip_exif: boolean;
      external_default_model: string;
      backup_auto_days: number;
    }>) =>
      request<{ ok: boolean; prompt_rescored: boolean }>(
        "PUT",
        "/api/settings",
        patch,
      ),
    putApiKey: (provider: string, api_key: string) =>
      request<void>("PUT", "/api/settings/api-keys", { provider, api_key }),
    deleteApiKey: (provider: string) =>
      request<void>("DELETE", `/api/settings/api-keys/${provider}`),
    scanSaved: () =>
      request<{ queued: boolean; started: { local: number; dsm: number } }>(
        "POST",
        "/api/settings/scan-saved",
      ),
    excluded: () =>
      request<{ folders: { nas_id: string; path: string; count: number }[] }>(
        "GET",
        "/api/settings/excluded",
      ),
    restoreExcluded: (nas_id: string, path: string) =>
      request<{ restored: number; scan_started: boolean }>(
        "POST",
        "/api/settings/excluded/restore",
        { nas_id, path },
      ),
    deleteScannedFolder: (nas_id: string, path: string) =>
      request<{
        deleted_paths: number;
        deleted_photos: number;
        folder: string;
        nas_id: string;
      }>("DELETE", "/api/settings/scanned-paths", { nas_id, path }),
  },
  nas: {
    status: () =>
      request<{
        configured: boolean;
        base_url?: string;
        username?: string;
        use_otp?: boolean;
        password_in_keyring?: boolean;
      }>("GET", "/api/nas/status"),
    folders: (path: string = "") =>
      request<{
        path: string;
        items: { name: string; path: string; isdir: boolean; size?: number }[];
      }>("GET", `/api/nas/folders?path=${encodeURIComponent(path)}`),
  },
  eval: {
    queue: () => request<QueueCounts>("GET", "/api/eval/queue"),
    process: (max_jobs: number | null = null) =>
      request<{ queued: boolean }>("POST", "/api/eval/process", { max_jobs }),
    retryFailed: () => request<{ requeued: number }>("POST", "/api/eval/retry-failed"),
    getPrompt: () =>
      request<{ prompt: string; default: string }>("GET", "/api/eval/prompt"),
    putPrompt: (prompt: string) =>
      request<{ prompt: string }>("PUT", "/api/eval/prompt", { prompt }),
    rescorePrompt: () =>
      request<{ queued: boolean }>("POST", "/api/eval/rescore-prompt"),
    getDocumentaryPrompt: () =>
      request<{ prompt: string; default: string }>("GET", "/api/eval/documentary-prompt"),
    putDocumentaryPrompt: (prompt: string) =>
      request<{ prompt: string }>("PUT", "/api/eval/documentary-prompt", { prompt }),
    rescoreDocumentary: () =>
      request<{ queued: boolean }>("POST", "/api/eval/rescore-documentary"),
    reembed: () => request<ReembedStatus>("GET", "/api/eval/reembed"),
    setReembed: (enabled: boolean) =>
      request<ReembedStatus>("PUT", "/api/eval/reembed", { enabled }),
  },
};

export interface ReembedStatus {
  enabled: boolean;
  model: string;
  done: number;
  remaining: number;
  failed_this_run: number;
}
