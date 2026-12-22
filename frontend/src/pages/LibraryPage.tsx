import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  api,
  type ClusterItem,
  type LibraryItem,
  type PhotoSummary,
  type PortfolioSummary,
  type QueueCounts,
  type ScanJob,
} from "../api";
import { useEscape } from "../useEscape";
import { ContestsPage } from "./ContestsPage";
import { PhotoModal } from "./PhotoModal";
import { PortfoliosPage } from "./PortfoliosPage";
import { SettingsPage } from "./SettingsPage";
import { ToastStack, type ToastItem } from "./Toast";

const SORT_OPTIONS = [
  { value: "-taken_at", label: "촬영일 ↓" },
  { value: "taken_at", label: "촬영일 ↑" },
  { value: "-final", label: "점수 ↓ (사용자 우선)" },
  { value: "-score", label: "미학 점수 ↓" },
  { value: "score", label: "미학 점수 ↑" },
  { value: "-prompt", label: "prompt 점수 ↓" },
  { value: "prompt", label: "prompt 점수 ↑" },
  { value: "-doc", label: "다큐 점수 ↓" },
  { value: "doc", label: "다큐 점수 ↑" },
  { value: "-id", label: "최근 등록" },
];

const PAGE_SIZE = 200;
// 새로고침(사진 창 닫기 등) 때 이미 펼쳐 둔 만큼 다시 불러오되 이 이상은 처음부터.
const MAX_REFRESH = 1000;

const itemKey = (it: LibraryItem) =>
  it.type === "cluster" ? `c-${it.cluster_id}` : `p-${it.id}`;

export function LibraryPage({ onLogout }: { onLogout: () => void }) {
  const [items, setItems] = useState<LibraryItem[]>([]);
  const [total, setTotal] = useState(0);
  const [minScore, setMinScore] = useState<number>(80.0);
  const [sort, setSort] = useState<string>("-doc");
  const [loading, setLoading] = useState(false);
  const [openPhotoId, setOpenPhotoId] = useState<number | null>(null);
  const [openCluster, setOpenCluster] = useState<ClusterItem | null>(null);
  const [queue, setQueue] = useState<QueueCounts | null>(null);
  const [showSettings, setShowSettings] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [searchActive, setSearchActive] = useState(false);
  // 지금 보고 있는 결과의 검색어 (입력창은 그 뒤에 고쳤을 수 있다)
  const activeQuery = useRef("");
  const [keyword, setKeyword] = useState("");
  // 입력 중에는 매 글자마다 목록을 다시 받지 않도록 잠시 멈췄을 때만 반영한다.
  const [debouncedKeyword, setDebouncedKeyword] = useState("");
  const [loadingMore, setLoadingMore] = useState(false);
  const [listError, setListError] = useState<string | null>(null);
  // 목록 요청 순번 — 늦게 도착한 이전 요청(정렬·필터를 빠르게 바꿀 때)의 응답은 버린다.
  const listSeq = useRef(0);
  const itemsLen = useRef(0);
  const [advancedFilter, setAdvancedFilter] = useState<"all" | "with" | "without">("all");
  const [clusterMode, setClusterMode] = useState(true);
  const [clusterDistance, setClusterDistance] = useState<number>(8);
  // 슬라이더를 끄는 동안 값마다 다시 묶지 않도록(전체 보기는 수 초 걸린다) 멈춘 뒤에 반영한다.
  const [debouncedDistance, setDebouncedDistance] = useState<number>(8);
  const [selected, setSelectedSet] = useState<Set<number>>(new Set());
  const [showPortfolios, setShowPortfolios] = useState(false);
  const [portfolios, setPortfolios] = useState<PortfolioSummary[]>([]);
  const [showContests, setShowContests] = useState(false);
  const [toasts, setToasts] = useState<ToastItem[]>([]);

  // 썸네일 깨짐 추적 → 안내 배너 + NAS 재스캔.
  // brokenThumbs: 불러오지 못한 사진 id. thumbBust: 재스캔 후 썸네일을 다시 요청하기 위한 값.
  const [brokenThumbs, setBrokenThumbs] = useState<Set<number>>(new Set());
  const [brokenDismissed, setBrokenDismissed] = useState(false);
  const [rescanState, setRescanState] = useState<"idle" | "starting" | "running">("idle");
  const [thumbBust, setThumbBust] = useState(0);
  // 진행 중인 경로 복구(relocate) 잡 id — 이 잡들만 직접 조회해 완료를 판단한다.
  // (relocate 잡은 후속 스캔까지 모두 끝난 뒤에 done이 된다.)
  const rescanJobIds = useRef<number[] | null>(null);
  const reportBrokenThumb = useCallback((id: number) => {
    setBrokenThumbs((cur) => (cur.has(id) ? cur : new Set(cur).add(id)));
  }, []);
  // 깨졌던 썸네일이 다시 불러와지면 목록에서 뺀다 (배너 숫자가 줄어든다).
  const reportThumbLoaded = useCallback((id: number) => {
    setBrokenThumbs((cur) => {
      if (!cur.has(id)) return cur;
      const next = new Set(cur);
      next.delete(id);
      return next;
    });
  }, []);
  // 경로 복구 진행 중 깨진 썸네일만 주기적으로 다시 요청 — 다시 연결은 몇 분이면 끝나지만
  // 이어지는 전체 스캔은 오래 걸리므로, 잡 완료까지 기다리지 않고 고쳐진 것부터 보여준다.
  const [brokenRetry, setBrokenRetry] = useState(0);
  const lastBrokenRetry = useRef(0);
  const BROKEN_RETRY_MS = 30_000;

  // 주기 폴링 기준선 — 첫 폴링은 과거 내역으로 토스트를 띄우지 않기 위해 추적
  const seenDoneJobs = useRef<Set<number>>(new Set());
  const prevEvalDone = useRef<number | null>(null);
  const pollReady = useRef(false);

  const pushToast = useCallback((text: string, kind: ToastItem["kind"]) => {
    const id = Date.now() + Math.random();
    setToasts((cur) => [...cur, { id, text, kind }]);
    window.setTimeout(
      () => setToasts((cur) => cur.filter((t) => t.id !== id)),
      9000,
    );
  }, []);

  const dismissToast = useCallback(
    (id: number) => setToasts((cur) => cur.filter((t) => t.id !== id)),
    [],
  );

  const toggleSelected = (id: number) =>
    setSelectedSet((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  const clearSelection = () => setSelectedSet(new Set());
  const selectAll = () =>
    setSelectedSet(
      new Set(
        items.flatMap((it) =>
          it.type === "cluster" ? it.members.map((m) => m.id) : [it.id],
        ),
      ),
    );

  useEffect(() => {
    const t = setTimeout(() => setDebouncedKeyword(keyword), 400);
    return () => clearTimeout(t);
  }, [keyword]);

  useEffect(() => {
    const t = setTimeout(() => setDebouncedDistance(clusterDistance), 400);
    return () => clearTimeout(t);
  }, [clusterDistance]);

  useEffect(() => {
    itemsLen.current = items.length;
  }, [items]);

  const listQuery = useMemo(
    () => ({
      min_score: minScore,
      sort,
      q: debouncedKeyword.trim() || undefined,
      has_advanced:
        advancedFilter === "with" ? true : advancedFilter === "without" ? false : undefined,
      cluster: clusterMode || undefined,
      cluster_distance: clusterMode ? debouncedDistance : undefined,
    }),
    [minScore, sort, debouncedKeyword, advancedFilter, clusterMode, debouncedDistance],
  );

  // 조건이 바뀌면 선택을 비운다 — 화면에서 사라진 사진이 일괄 삭제·추가 대상에 남지 않게.
  useEffect(() => {
    setSelectedSet(new Set());
  }, [listQuery]);

  /** 첫 페이지부터 다시 받는다. keep=true면 지금까지 펼친 만큼(최대 MAX_REFRESH) 유지. */
  const fetchList = useCallback(
    async (keep = false) => {
      const seq = ++listSeq.current;
      const limit = keep
        ? Math.min(Math.max(PAGE_SIZE, itemsLen.current), MAX_REFRESH)
        : PAGE_SIZE;
      setLoading(true);
      try {
        const res = await api.photos.list({ ...listQuery, limit, offset: 0 });
        if (seq !== listSeq.current) return;
        setItems(res.items);
        setTotal(res.total);
        setSearchActive(false);
        setListError(null);
      } catch (e) {
        if (seq !== listSeq.current) return;
        setListError(e instanceof Error ? e.message : String(e));
      } finally {
        if (seq === listSeq.current) setLoading(false);
      }
    },
    [listQuery],
  );

  const loadMore = useCallback(async () => {
    const seq = listSeq.current;
    setLoadingMore(true);
    try {
      const res = await api.photos.list({
        ...listQuery,
        limit: PAGE_SIZE,
        offset: itemsLen.current,
      });
      if (seq !== listSeq.current) return; // 그 사이 조건이 바뀌었다
      setItems((prev) => {
        const seen = new Set(prev.map(itemKey));
        return [...prev, ...res.items.filter((it) => !seen.has(itemKey(it)))];
      });
      setTotal(res.total);
    } catch (e) {
      if (seq === listSeq.current) pushToast(`더 불러오기 실패: ${e instanceof Error ? e.message : e}`, "scan");
    } finally {
      setLoadingMore(false);
    }
  }, [listQuery, pushToast]);

  // 첫 진입 시 settings에서 임계값 로드
  useEffect(() => {
    void api.settings
      .get()
      .then((s) => setMinScore(s.library_min_score))
      .catch(() => {});
  }, []);

  const runSearch = useCallback(async (query: string) => {
    const q = query.trim();
    if (!q) {
      setSearchActive(false);
      void fetchList();
      return;
    }
    const seq = ++listSeq.current; // 진행 중인 목록 요청의 응답이 검색 결과를 덮지 않게
    setLoading(true);
    try {
      const res = await api.photos.search(q, 100);
      if (seq !== listSeq.current) return;
      activeQuery.current = q;
      setSearchActive(true);
      // search 응답은 PhotoSummary 호환 — 부족 필드 보강
      const photos: PhotoSummary[] = res.items.map((it) => ({
        type: "photo",
        id: it.id,
        sha256: "",
        taken_at: it.taken_at,
        camera_make: null,
        camera_model: it.camera_model,
        lens_model: null,
        iso: null,
        aperture: null,
        shutter: null,
        focal_mm: null,
        gps_lat: null,
        gps_lon: null,
        width: it.width,
        height: it.height,
        size_bytes: 0,
        score: null,
        raw_score: null,
        eval_model_id: null,
        prompt_score: null,
        prompt_raw: null,
        documentary_score: null,
        documentary_raw: null,
        user_score: null,
        final_score: null,
        similarity: it.similarity,
        thumb_url: it.thumb_url,
      }));
      setItems(photos);
      setTotal(res.total);
      setListError(null);
    } catch (e) {
      if (seq === listSeq.current) setListError(e instanceof Error ? e.message : String(e));
    } finally {
      if (seq === listSeq.current) setLoading(false);
    }
  }, [fetchList]);

  // 사진 창을 닫거나 삭제하는 등 내용만 바뀌었을 때: 보고 있던 검색 또는 목록을 다시 받는다.
  const refreshList = useCallback(() => {
    if (searchActive) void runSearch(activeQuery.current);
    else void fetchList(true);
  }, [searchActive, runSearch, fetchList]);

  // 평가 큐 + 스캔 잡을 함께 폴링. 새 스캔/평가 완료를 감지하면 토스트로 알림.
  const pollActivity = useCallback(async () => {
    let q: QueueCounts;
    let jobs: ScanJob[];
    try {
      [q, jobs] = await Promise.all([
        api.eval.queue(),
        api.scan.jobs({ limit: 20 }),
      ]);
    } catch {
      return; // 무시 — 인증 만료 등은 상위 App에서 처리
    }
    setQueue(q);

    // 새로고침 후 첫 폴링: 진행 중인 경로 복구가 있으면 배너의 '진행 중' 상태를 되살린다.
    // 후속 스캔 잡이 많으면 최근 목록에서 밀려날 수 있어 running 잡만 따로 조회한다.
    if (!pollReady.current && !rescanJobIds.current) {
      try {
        const running = await api.scan.jobs({ state: "running", limit: 100 });
        const ids = running
          .filter((j) => (j.folders ?? "").includes('"relocate"'))
          .map((j) => j.id);
        if (ids.length > 0) {
          rescanJobIds.current = ids;
          setRescanState("running");
        }
      } catch {
        /* 무시 */
      }
    }

    // 경로 복구 완료 감지: 추적 중인 relocate 잡이 모두 끝나면 썸네일을 다시 요청.
    const trackIds = rescanJobIds.current;
    if (trackIds && trackIds.length > 0 && Date.now() - lastBrokenRetry.current >= BROKEN_RETRY_MS) {
      lastBrokenRetry.current = Date.now();
      setBrokenRetry(Date.now()); // 진행 중에도 깨진 썸네일만 다시 시도
    }
    if (trackIds && trackIds.length > 0) {
      let tracked: ScanJob[] | null = null;
      try {
        tracked = await Promise.all(trackIds.map((id) => api.scan.job(id)));
      } catch {
        tracked = null; // 다음 폴링에서 다시 시도
      }
      if (tracked && tracked.every((j) => j.state !== "running" && j.state !== "pending")) {
        rescanJobIds.current = null;
        setRescanState("idle");
        setBrokenThumbs(new Set());
        setBrokenDismissed(false);
        setThumbBust(Date.now());
        // relocate 잡: changed = 다시 연결한 파일 수, skipped = 이름으로 찾지 못한 폴더 수
        const relinked = tracked.reduce((n, j) => n + j.changed, 0);
        const notFound = tracked.reduce((n, j) => n + j.skipped, 0);
        const bad = tracked.filter((j) => j.state !== "done");
        if (bad.length > 0) {
          pushToast(
            `⚠️ 경로 복구가 완료되지 않았습니다 (${bad.map((j) => j.state).join(", ")}) — ` +
              (bad[0].error ?? "스캔 기록을 확인하세요"),
            "scan",
          );
        } else {
          pushToast(
            `🔄 옮겨진 사진 ${relinked}장을 새 위치에 다시 연결했습니다` +
              (notFound > 0 ? ` (이름으로 못 찾은 폴더 ${notFound}개는 전체 스캔으로 확인)` : ""),
            "scan",
          );
        }
      }
    }

    if (!pollReady.current) {
      // 첫 폴링은 기준선만 기록 — 과거 내역으로 토스트를 띄우지 않음
      for (const j of jobs) {
        if (j.state === "done") seenDoneJobs.current.add(j.id);
      }
      prevEvalDone.current = q.done;
      pollReady.current = true;
      return;
    }

    // 스캔 완료 → 신규 발견 알림 (같은 주기에 끝난 잡은 합산해 한 번만)
    let newlyFound = 0;
    for (const j of jobs) {
      if (j.state === "done" && !seenDoneJobs.current.has(j.id)) {
        seenDoneJobs.current.add(j.id);
        newlyFound += j.new_photos;
        // 경로 복구 잡의 error는 위에서 따로 알린다
        if (j.error && !(j.folders ?? "").includes('"relocate"')) {
          pushToast(`⚠️ 스캔은 끝났지만 ${j.error}`, "scan");
        }
      }
    }
    if (newlyFound > 0) {
      pushToast(`📷 새 사진 ${newlyFound}장 발견 — 평가를 시작합니다`, "scan");
    }

    // 평가 완료 → done 누적값 증가분만큼 알림
    if (prevEvalDone.current !== null && q.done > prevEvalDone.current) {
      const delta = q.done - prevEvalDone.current;
      pushToast(`✅ 새 사진 ${delta}장 평가 완료`, "eval");
    }
    prevEvalDone.current = q.done;
  }, [pushToast]);

  useEffect(() => {
    void fetchList();
  }, [fetchList]);

  // NAS·서버가 느리면 한 번의 폴링이 5초를 넘길 수 있다 — 겹쳐 돌면 같은 완료를 두 번
  // 알리거나 상태를 두 번 초기화하므로, 이전 폴링이 끝나지 않았으면 건너뛴다.
  const pollBusy = useRef(false);
  useEffect(() => {
    const tick = async () => {
      if (pollBusy.current) return;
      pollBusy.current = true;
      try {
        await pollActivity();
      } finally {
        pollBusy.current = false;
      }
    };
    void tick();
    const id = setInterval(() => void tick(), 5000);
    return () => clearInterval(id);
  }, [pollActivity]);

  const triggerScan = async () => {
    const folder = window.prompt("로컬 폴더 절대경로:");
    if (!folder) return;
    try {
      await api.scan.local(folder);
      alert("로컬 스캔이 백그라운드로 시작되었습니다.");
    } catch (e) {
      alert(`실패: ${e instanceof Error ? e.message : e}`);
    }
  };

  const triggerNasScan = async () => {
    let nasStatus;
    try {
      nasStatus = await api.nas.status();
    } catch (e) {
      alert(`NAS 상태 조회 실패: ${e instanceof Error ? e.message : e}`);
      return;
    }
    if (!nasStatus.configured) {
      alert(
        "NAS가 아직 설정되지 않았습니다.\n" +
          "PowerShell에서 'python -m scripts.nas_login --url http://NAS:5000 --user <USER>'을 먼저 실행하세요.",
      );
      return;
    }
    const folder = window.prompt(
      `NAS 폴더 절대경로 (예: /photo/My Pictures-2023):\n계정: ${nasStatus.username} @ ${nasStatus.base_url}`,
      "/photo",
    );
    if (!folder) return;
    try {
      await api.scan.dsm(folder);
      alert("NAS 스캔이 백그라운드로 시작되었습니다.");
    } catch (e) {
      alert(`실패: ${e instanceof Error ? e.message : e}`);
    }
  };

  const triggerRescanNas = async () => {
    setRescanState("starting");
    try {
      const res = await api.scan.rescanNas();
      let ids = res.job_ids;
      if (ids.length > 0) {
        pushToast(`🔍 옮겨진 폴더 찾는 중 (${res.started.join(", ")}) — 몇 분 걸릴 수 있습니다`, "scan");
      } else {
        // 이미 돌고 있음 — 진행 중인 경로 복구 잡을 찾아 그 완료를 기다린다.
        const running = await api.scan.jobs({ state: "running", limit: 100 });
        ids = running.filter((j) => (j.folders ?? "").includes('"relocate"')).map((j) => j.id);
        pushToast(
          ids.length > 0
            ? `이미 경로 복구 중입니다 (${res.already_running.join(", ")})`
            : `같은 폴더의 다른 스캔이 진행 중입니다 (${res.already_running.join(", ")}) — 끝난 뒤 다시 시도하세요`,
          "scan",
        );
      }
      if (ids.length > 0) {
        rescanJobIds.current = ids;
        setRescanState("running");
      } else {
        setRescanState("idle");
      }
    } catch (e) {
      rescanJobIds.current = null;
      setRescanState("idle");
      alert(`경로 복구 시작 실패: ${e instanceof Error ? e.message : e}`);
    }
  };

  const triggerEval = async () => {
    try {
      await api.eval.process(null);
      alert("평가 워커가 시작되었습니다. 완료되면 목록을 새로고침해 주세요.");
    } catch (e) {
      alert(`실패: ${e instanceof Error ? e.message : e}`);
    }
  };

  const retryFailedEval = async () => {
    try {
      const r = await api.eval.retryFailed();
      alert(`${r.requeued}장을 다시 평가합니다.`);
      void pollActivity();
    } catch (e) {
      alert(`실패: ${e instanceof Error ? e.message : e}`);
    }
  };

  const refreshPortfolios = useCallback(() => {
    void api.portfolios.list().then(setPortfolios).catch(() => {});
  }, []);

  useEffect(() => {
    refreshPortfolios();
  }, [refreshPortfolios]);

  const bulkDelete = async () => {
    if (selected.size === 0) return;
    if (
      !window.confirm(
        `${selected.size}개 사진을 라이브러리에서 삭제합니다.\n\n` +
          "DB 레코드 + 썸네일 캐시만 삭제됩니다 (원본 파일은 보존).\n" +
          "다시 스캔해도 등록되지 않습니다. 되돌리려면 설정의 '제외된 사진'을 이용하세요.",
      )
    )
      return;
    try {
      const r = await api.photos.bulkDelete([...selected]);
      alert(`삭제됨: ${r.deleted}장 (원본 보존)`);
      clearSelection();
      refreshList();
    } catch (e) {
      alert(`실패: ${e instanceof Error ? e.message : e}`);
    }
  };

  const addToPortfolio = async () => {
    if (selected.size === 0) return;
    let target: number | "new" | null = null;
    if (portfolios.length === 0) {
      target = "new";
    } else {
      const choices = portfolios
        .map((p, i) => `${i + 1}. ${p.name} (${p.count})`)
        .join("\n");
      const ans = window.prompt(
        `포트폴리오 선택 (번호 입력, 새로 만들려면 "new"):\n\n${choices}`,
        "new",
      );
      if (!ans) return;
      if (ans.trim().toLowerCase() === "new") target = "new";
      else {
        const idx = parseInt(ans, 10) - 1;
        if (Number.isNaN(idx) || idx < 0 || idx >= portfolios.length) {
          alert("잘못된 입력");
          return;
        }
        target = portfolios[idx].id;
      }
    }
    try {
      if (target === "new") {
        const name = window.prompt("새 포트폴리오 이름:");
        if (!name?.trim()) return;
        await api.portfolios.create(name.trim(), undefined, [...selected]);
        alert(`"${name}" 포트폴리오 생성됨 (${selected.size}장)`);
      } else if (typeof target === "number") {
        const r = await api.portfolios.addItems(target, [...selected]);
        alert(`${r.added}장 추가됨`);
      }
      clearSelection();
      refreshPortfolios();
    } catch (e) {
      alert(`실패: ${e instanceof Error ? e.message : e}`);
    }
  };

  return (
    <div className="app">
      <header className="header">
        <h1>Photo Archive Evaluator</h1>
        <div className="header-right">
          <button className="ghost" onClick={triggerScan}>
            로컬 스캔
          </button>
          <button className="ghost" onClick={triggerNasScan}>
            NAS 스캔
          </button>
          <button className="ghost" onClick={() => setShowPortfolios(true)}>
            포트폴리오
          </button>
          <button className="ghost" onClick={() => setShowContests(true)}>
            공모전
          </button>
          <button className="ghost" onClick={() => setShowSettings(true)}>
            설정
          </button>
          <button className="ghost" onClick={triggerEval}>
            평가 처리
          </button>
          <button className="ghost" onClick={() => void fetchList()}>
            새로고침
          </button>
          <button className="ghost" onClick={onLogout}>
            로그아웃
          </button>
        </div>
      </header>
      <div className="toolbar">
        <label style={{ flex: "1 1 240px", minWidth: 200 }}>
          시맨틱 검색 (CLIP)
          <input
            type="search"
            placeholder='예: "portrait with bokeh"'
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void runSearch(searchQuery);
            }}
            style={{ width: "100%" }}
          />
        </label>
        <label style={{ flex: "1 1 200px", minWidth: 160 }}>
          키워드 (카메라/렌즈/경로)
          <input
            type="search"
            placeholder='예: "X-E4", "2018"'
            value={keyword}
            onChange={(e) => setKeyword(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") setDebouncedKeyword(keyword);
            }}
            disabled={searchActive}
            style={{ width: "100%" }}
          />
        </label>
        <label>
          최소 점수
          <select
            value={String(minScore)}
            onChange={(e) => setMinScore(parseFloat(e.target.value))}
            disabled={searchActive}
          >
            {![0, 40, 60, 70, 80, 90, 95].includes(minScore) && (
              // 설정에서 목록에 없는 값(예: 75)을 기본값으로 저장한 경우에도 그대로 보이게
              <option value={String(minScore)}>{minScore} 이상 (설정값)</option>
            )}
            <option value="0">전체</option>
            <option value="40">40 이상</option>
            <option value="60">60 이상</option>
            <option value="70">70 이상</option>
            <option value="80">80 이상 (기본)</option>
            <option value="90">90 이상</option>
            <option value="95">95 이상</option>
          </select>
        </label>
        <label>
          정렬
          <select
            value={sort}
            onChange={(e) => setSort(e.target.value)}
            disabled={searchActive}
          >
            {SORT_OPTIONS.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </select>
        </label>
        <label>
          고급 평가
          <select
            value={advancedFilter}
            onChange={(e) =>
              setAdvancedFilter(e.target.value as "all" | "with" | "without")
            }
            disabled={searchActive}
          >
            <option value="all">전체</option>
            <option value="with">있는 것만</option>
            <option value="without">없는 것만</option>
          </select>
        </label>
        <label style={{ display: "flex", flexDirection: "row", alignItems: "center", gap: 6 }}>
          <input
            type="checkbox"
            checked={clusterMode}
            onChange={(e) => setClusterMode(e.target.checked)}
            disabled={searchActive}
            style={{ margin: 0, padding: 0 }}
          />
          <span>유사 사진 묶기</span>
        </label>
        {clusterMode && (
          <label style={{ minWidth: 200 }}>
            유사도 ({clusterDistance})
            <div
              style={{
                display: "flex",
                gap: 8,
                alignItems: "center",
              }}
            >
              <input
                type="range"
                min={2}
                max={20}
                step={1}
                value={clusterDistance}
                onChange={(e) => setClusterDistance(parseInt(e.target.value, 10))}
                disabled={searchActive}
                style={{ flex: 1, padding: 0 }}
                title={`hamming distance ≤ ${clusterDistance} (작을수록 엄격)`}
              />
              <select
                value={String(clusterDistance)}
                onChange={(e) => setClusterDistance(parseInt(e.target.value, 10))}
                disabled={searchActive}
                style={{ padding: "2px 6px", fontSize: 12 }}
              >
                <option value="4">4 (엄격)</option>
                <option value="8">8 (기본)</option>
                <option value="12">12 (느슨)</option>
                <option value="16">16 (매우 느슨)</option>
              </select>
            </div>
          </label>
        )}
        {searchActive && (
          <button
            className="ghost"
            onClick={() => {
              setSearchQuery("");
              void fetchList();
            }}
          >
            검색 종료
          </button>
        )}
        <div className="stats">
          <div>
            결과: <span className="stat-num">{total}</span>장
          </div>
          {queue && (
            <div>
              큐: 대기 <span className="stat-num">{queue.pending}</span> / 처리중{" "}
              <span className="stat-num">{queue.in_progress}</span> / 완료{" "}
              <span className="stat-num">{queue.done}</span>
              {queue.failed > 0 && (
                <span style={{ color: "var(--danger)" }}>
                  {" "}/ 미평가 <span className="stat-num">{queue.failed}</span>{" "}
                  <button
                    className="ghost"
                    style={{ padding: "1px 6px", fontSize: 11 }}
                    title="평가에 실패했거나 빠진 사진을 다시 대기열에 넣습니다"
                    onClick={retryFailedEval}
                  >
                    다시 평가
                  </button>
                </span>
              )}
              {queue.paused_reason && (
                <div style={{ color: "var(--danger)" }}>평가 멈춤: {queue.paused_reason}</div>
              )}
            </div>
          )}
        </div>
      </div>

      {selected.size > 0 && (
        <div
          style={{
            background: "var(--accent)",
            color: "white",
            padding: "10px 20px",
            display: "flex",
            gap: 12,
            alignItems: "center",
            position: "sticky",
            top: 50,
            zIndex: 9,
          }}
        >
          <span style={{ fontWeight: 600 }}>{selected.size}개 선택됨</span>
          <button className="ghost" onClick={selectAll}>현재 페이지 전체</button>
          <button className="ghost" onClick={clearSelection}>선택 해제</button>
          <span style={{ flex: 1 }} />
          <button className="ghost" onClick={addToPortfolio}>포트폴리오에 추가</button>
          <button
            onClick={bulkDelete}
            style={{ background: "var(--danger)" }}
          >
            삭제
          </button>
        </div>
      )}

      {(rescanState !== "idle" || (brokenThumbs.size > 0 && !brokenDismissed)) && (
        <div className="thumb-warning">
          {rescanState === "idle" ? (
            <>
              <span>
                ⚠️ 원본을 찾지 못한 사진이 <b>{brokenThumbs.size}장</b> 있습니다. NAS에서 폴더를
                옮겼다면 새 위치를 찾아 다시 연결할 수 있습니다 (평가 점수는 유지됩니다).
              </span>
              <button onClick={() => void triggerRescanNas()}>옮겨진 폴더 찾기</button>
              <button className="ghost" onClick={() => setBrokenDismissed(true)}>
                닫기
              </button>
            </>
          ) : (
            <span>
              🔍 옮겨진 폴더를 찾아 다시 연결하는 중
              {rescanState === "starting" ? " (시작 중)" : ""}... 이름으로 찾지 못한 폴더가
              있으면 이어서 전체 스캔을 합니다. 끝나면 썸네일을 자동으로 다시 불러옵니다.
            </span>
          )}
        </div>
      )}

      {listError && (
        <div className="thumb-warning">
          <span>⚠️ 목록을 불러오지 못했습니다: {listError}</span>
          <button className="ghost" onClick={() => void fetchList()}>
            다시 시도
          </button>
        </div>
      )}

      {loading && items.length === 0 ? (
        <div className="empty">불러오는 중...</div>
      ) : items.length === 0 ? (
        <div className="empty">조건에 맞는 사진이 없습니다.</div>
      ) : (
        <div className="grid">
          {items.map((it) =>
            it.type === "cluster" ? (
              <ClusterCard
                key={`c-${it.cluster_id}`}
                cluster={it}
                onClick={() => setOpenCluster(it)}
                thumbBust={
                  brokenThumbs.has(it.members[0]?.id) && brokenRetry ? brokenRetry : thumbBust
                }
                onThumbError={reportBrokenThumb}
                onThumbLoad={reportThumbLoaded}
              />
            ) : (
              <Card
                key={it.id}
                photo={it}
                isSelected={selected.has(it.id)}
                onToggleSelect={() => toggleSelected(it.id)}
                onClick={() => setOpenPhotoId(it.id)}
                thumbBust={brokenThumbs.has(it.id) && brokenRetry ? brokenRetry : thumbBust}
                onThumbError={reportBrokenThumb}
                onThumbLoad={reportThumbLoaded}
              />
            ),
          )}
        </div>
      )}

      {!searchActive && items.length > 0 && items.length < total && (
        <div style={{ display: "flex", justifyContent: "center", margin: "16px 0 32px" }}>
          <button className="ghost" disabled={loadingMore} onClick={() => void loadMore()}>
            {loadingMore ? "불러오는 중..." : `더 보기 (${items.length} / ${total})`}
          </button>
        </div>
      )}

      {openCluster && (
        <ClusterDetailModal
          cluster={openCluster}
          isSelected={(id) => selected.has(id)}
          onToggleSelect={toggleSelected}
          onOpenPhoto={(id) => {
            setOpenCluster(null);
            setOpenPhotoId(id);
          }}
          onClose={() => setOpenCluster(null)}
        />
      )}

      {openPhotoId !== null && (
        <PhotoModal
          photoId={openPhotoId}
          onClose={() => {
            setOpenPhotoId(null);
            refreshList();
          }}
        />
      )}

      {showPortfolios && (
        <PortfoliosPage
          portfolios={portfolios}
          onClose={() => {
            setShowPortfolios(false);
            refreshPortfolios();
          }}
          onRefresh={refreshPortfolios}
          onOpenPhoto={(id) => setOpenPhotoId(id)}
        />
      )}

      {showSettings && (
        <SettingsPage
          onClose={() => {
            setShowSettings(false);
            // 설정에서 바꾼 기본 최소 점수를 반영 (값이 같으면 목록만 새로고침)
            void api.settings
              .get()
              .then((st) => {
                if (st.library_min_score !== minScore) setMinScore(st.library_min_score);
                else refreshList();
              })
              .catch(() => refreshList());
          }}
        />
      )}

      {showContests && (
        <ContestsPage
          onClose={() => {
            setShowContests(false);
            refreshPortfolios();
          }}
          onOpenPhoto={(id) => setOpenPhotoId(id)}
        />
      )}

      <ToastStack toasts={toasts} onDismiss={dismissToast} />
    </div>
  );
}

/** 재스캔 후 다시 요청하도록 썸네일 URL에 캐시 무효화 값을 붙인다. */
function thumbSrc(url: string, bust?: number): string {
  if (!bust) return url;
  return `${url}${url.includes("?") ? "&" : "?"}r=${bust}`;
}

// 썸네일 요청이 일시적으로 실패(NAS 502·타임아웃 등)하면 잠시 뒤 다시 요청한다.
// 모두 실패해야 깨진 썸네일로 보고한다.
const THUMB_RETRY_DELAYS_MS = [2_000, 8_000, 20_000];

function RetryingThumb({
  id,
  url,
  bust,
  alt,
  onThumbError,
  onThumbLoad,
}: {
  id: number;
  url: string;
  bust?: number;
  alt: string;
  onThumbError?: (id: number) => void;
  onThumbLoad?: (id: number) => void;
}) {
  const [attempt, setAttempt] = useState(0);
  const timer = useRef<number | null>(null);

  // 외부에서 다시 요청하라고 하면(bust 변경) 재시도 횟수를 초기화. 대기 중인 재시도
  // 타이머도 취소한다 — 남아 있으면 초기화 직후 attempt를 다시 올린다.
  useEffect(() => {
    if (timer.current !== null) {
      window.clearTimeout(timer.current);
      timer.current = null;
    }
    setAttempt(0);
  }, [bust, url]);
  useEffect(
    () => () => {
      if (timer.current !== null) window.clearTimeout(timer.current);
    },
    [],
  );

  const base = thumbSrc(url, bust);
  const src =
    attempt === 0 ? base : `${base}${base.includes("?") ? "&" : "?"}retry=${attempt}`;

  return (
    <img
      src={src}
      alt={alt}
      className="thumb"
      loading="lazy"
      onError={() => {
        if (attempt < THUMB_RETRY_DELAYS_MS.length) {
          timer.current = window.setTimeout(
            () => setAttempt((a) => a + 1),
            THUMB_RETRY_DELAYS_MS[attempt],
          );
        } else {
          onThumbError?.(id);
        }
      }}
      onLoad={() => onThumbLoad?.(id)}
    />
  );
}

function Card({
  photo,
  isSelected,
  onClick,
  onToggleSelect,
  thumbBust,
  onThumbError,
  onThumbLoad,
}: {
  photo: PhotoSummary;
  isSelected: boolean;
  onClick: () => void;
  onToggleSelect: () => void;
  thumbBust?: number;
  onThumbError?: (id: number) => void;
  onThumbLoad?: (id: number) => void;
}) {
  const displayScore = photo.final_score ?? photo.score;
  const userOverride = photo.user_score !== null && photo.user_score !== undefined;

  const scoreClass = useMemo(() => {
    if (displayScore === null || displayScore === undefined) return "score-1";
    // 0-100 → 5단계 색상 빈: 0-19=1, 20-39=2, 40-59=3, 60-79=4, 80-100=5
    const bin = Math.max(1, Math.min(5, Math.floor(displayScore / 20) + 1));
    return `score-${bin}`;
  }, [displayScore]);

  return (
    <div
      className="card"
      onClick={onClick}
      style={isSelected ? { borderColor: "var(--accent)", boxShadow: "0 0 0 2px var(--accent)" } : {}}
    >
      <RetryingThumb
        id={photo.id}
        url={photo.thumb_url}
        bust={thumbBust}
        alt={`photo ${photo.id}`}
        onThumbError={onThumbError}
        onThumbLoad={onThumbLoad}
      />
      <div
        onClick={(e) => {
          e.stopPropagation();
          onToggleSelect();
        }}
        title={isSelected ? "선택 해제" : "선택"}
        style={{
          position: "absolute",
          top: 6,
          left: 6,
          width: 22,
          height: 22,
          borderRadius: 4,
          background: isSelected ? "var(--accent)" : "rgba(0, 0, 0, 0.5)",
          color: "white",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          fontSize: 14,
          fontWeight: 700,
          cursor: "pointer",
          border: "1px solid rgba(255, 255, 255, 0.3)",
        }}
      >
        {isSelected ? "✓" : ""}
      </div>
      {displayScore !== null && displayScore !== undefined && (
        <div
          className={`score-badge ${scoreClass}`}
          title={userOverride ? "사용자 점수" : "AI 점수"}
        >
          {userOverride ? "★ " : ""}
          {displayScore.toFixed(1)}
          <span style={{ opacity: 0.7, fontSize: "0.85em" }}>/100</span>
        </div>
      )}
      {photo.similarity !== undefined && (
        <div className="score-badge score-1" title="검색어와의 유사도 (AI 점수가 아님)">
          유사도 {photo.similarity.toFixed(3)}
        </div>
      )}
      {photo.advanced_review_count && photo.advanced_review_count > 0 ? (
        <div
          title={`고급 평가 ${photo.advanced_review_count}건`}
          style={{
            position: "absolute",
            top: 6,
            right: displayScore !== null && displayScore !== undefined ? 80 : 6,
            background: "rgba(140, 80, 220, 0.92)",
            color: "white",
            padding: "2px 7px",
            borderRadius: 12,
            fontSize: 10,
            fontWeight: 600,
          }}
        >
          고급 {photo.advanced_review_count}
        </div>
      ) : null}
      {photo.documentary_score !== null && photo.documentary_score !== undefined ? (
        <div
          title={`다큐멘터리 점수 ${photo.documentary_score.toFixed(1)} / 100`}
          style={{
            position: "absolute",
            bottom: 36,
            right: 6,
            background: "rgba(40, 100, 60, 0.85)",
            color: "white",
            padding: "1px 6px",
            borderRadius: 10,
            fontSize: 10,
            fontWeight: 600,
          }}
        >
          DOC {photo.documentary_score.toFixed(0)}
        </div>
      ) : null}
      <div className="info">
        <span>{photo.camera_model ?? "-"}</span>
        <span>
          {photo.taken_at ? new Date(photo.taken_at).toLocaleDateString("ko-KR") : "-"}
        </span>
      </div>
    </div>
  );
}

function ClusterCard({
  cluster,
  onClick,
  thumbBust,
  onThumbError,
  onThumbLoad,
}: {
  cluster: ClusterItem;
  onClick: () => void;
  thumbBust?: number;
  onThumbError?: (id: number) => void;
  onThumbLoad?: (id: number) => void;
}) {
  const preview = cluster.members[0];
  return (
    <div
      className="card"
      onClick={onClick}
      style={{ position: "relative" }}
      title={`유사 사진 ${cluster.count}장`}
    >
      {/* 스택 효과: 뒤쪽 두 장이 살짝 어긋나 보이도록 */}
      <div
        style={{
          position: "absolute",
          inset: 0,
          background: "var(--panel)",
          border: "1px solid var(--border)",
          borderRadius: 8,
          transform: "translate(6px, 6px)",
          zIndex: 0,
        }}
      />
      <div
        style={{
          position: "absolute",
          inset: 0,
          background: "var(--panel-2)",
          border: "1px solid var(--border)",
          borderRadius: 8,
          transform: "translate(3px, 3px)",
          zIndex: 0,
        }}
      />
      <div style={{ position: "relative", zIndex: 1 }}>
        <RetryingThumb
          id={preview.id}
          url={preview.thumb_url}
          bust={thumbBust}
          alt={`cluster ${cluster.cluster_id}`}
          onThumbError={onThumbError}
          onThumbLoad={onThumbLoad}
        />
        <div
          style={{
            position: "absolute",
            top: 6,
            left: 6,
            background: "rgba(0,0,0,0.7)",
            color: "white",
            padding: "3px 9px",
            borderRadius: 12,
            fontSize: 11,
            fontWeight: 700,
            display: "flex",
            alignItems: "center",
            gap: 4,
          }}
        >
          ▣ {cluster.count}
        </div>
        <div className="info">
          <span style={{ color: "var(--text-dim)" }}>유사 {cluster.count}장</span>
          <span>
            {preview.taken_at
              ? new Date(preview.taken_at).toLocaleDateString("ko-KR")
              : "-"}
          </span>
        </div>
      </div>
    </div>
  );
}

function ClusterDetailModal({
  cluster,
  isSelected,
  onToggleSelect,
  onOpenPhoto,
  onClose,
}: {
  cluster: ClusterItem;
  isSelected: (id: number) => boolean;
  onToggleSelect: (id: number) => void;
  onOpenPhoto: (id: number) => void;
  onClose: () => void;
}) {
  useEscape(onClose);

  return (
    <div className="modal-bg" onClick={onClose} style={{ zIndex: 90 }}>
      <div
        className="modal"
        onClick={(e) => e.stopPropagation()}
        style={{
          flexDirection: "column",
          maxWidth: 1000,
          width: "100%",
          maxHeight: "90vh",
          padding: 0,
        }}
      >
        <div
          style={{
            padding: "14px 18px",
            borderBottom: "1px solid var(--border)",
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            flex: "0 0 auto",
          }}
        >
          <h3 style={{ margin: 0, fontSize: 14 }}>
            유사 사진 그룹 — {cluster.count}장
          </h3>
          <button className="ghost" onClick={onClose} style={{ fontSize: 12 }}>
            닫기
          </button>
        </div>
        <div
          style={{
            padding: 14,
            overflowY: "auto",
            flex: "1 1 auto",
          }}
        >
          <div className="grid" style={{ padding: 0 }}>
            {cluster.members.map((p) => (
              <Card
                key={p.id}
                photo={p}
                isSelected={isSelected(p.id)}
                onToggleSelect={() => onToggleSelect(p.id)}
                onClick={() => onOpenPhoto(p.id)}
              />
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
