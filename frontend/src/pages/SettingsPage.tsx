import { useEffect, useState } from "react";
import {
  api,
  type AppSettings,
  type BackupRecord,
  type ExternalModel,
  type ReembedStatus,
  type ScanJob,
} from "../api";

export function SettingsPage({ onClose }: { onClose: () => void }) {
  const [s, setS] = useState<AppSettings | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);
  const [backups, setBackups] = useState<BackupRecord[]>([]);
  const [failedJobs, setFailedJobs] = useState<ScanJob[]>([]);
  const [models, setModels] = useState<ExternalModel[]>([]);
  const [scannedPaths, setScannedPaths] = useState<{
    local: { nas_id: string; path: string; photo_count: number }[];
    dsm: { nas_id: string; path: string; photo_count: number }[];
  }>({ local: [], dsm: [] });

  const [excluded, setExcluded] = useState<{ nas_id: string; path: string; count: number }[]>([]);

  const reloadScannedPaths = () => {
    void api.settings.scannedPaths().then(setScannedPaths).catch(() => {});
    void api.settings.excluded().then((r) => setExcluded(r.folders)).catch(() => {});
  };

  const restoreExcluded = async (nasId: string, path: string) => {
    setBusy(true);
    setError(null);
    setInfo(null);
    try {
      const r = await api.settings.restoreExcluded(nasId, path);
      setInfo(
        `제외 해제 ${r.restored}개` +
          (r.scan_started ? " — 이 폴더를 다시 스캔합니다" : " — 스캔을 시작하지 못했습니다"),
      );
      reloadScannedPaths();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const loadFailed = () =>
    api.scan
      .jobs({ state: "failed", limit: 50 })
      .then(setFailedJobs)
      .catch(() => {});

  useEffect(() => {
    void api.settings
      .get()
      .then(setS)
      .catch((e) => setLoadError(e instanceof Error ? e.message : String(e)));
    void api.backup.list().then(setBackups).catch(() => {});
    void api.advanced.models().then((r) => setModels(r.models)).catch(() => {});
    reloadScannedPaths();
    void loadFailed();
  }, []);

  // 진행 중인 백업이 있으면 끝날 때까지 목록을 다시 받는다.
  const backupRunning = backups.some((b) => b.state === "running");
  useEffect(() => {
    if (!backupRunning) return;
    const t = setInterval(() => {
      void api.backup.list().then(setBackups).catch(() => {});
    }, 3000);
    return () => clearInterval(t);
  }, [backupRunning]);

  const retryAllFailed = async () => {
    setBusy(true);
    setError(null);
    setInfo(null);
    try {
      const r = await api.scan.retryFailed();
      setInfo(`${r.retried_jobs}개 잡에 대해 ${r.started_scans}개 스캔이 시작됨`);
      setTimeout(loadFailed, 2000);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const retryOne = async (id: number) => {
    setBusy(true);
    setError(null);
    try {
      await api.scan.retryJob(id);
      setInfo("다시 시도합니다.");
      setTimeout(loadFailed, 2000);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const deleteOne = async (id: number) => {
    setBusy(true);
    try {
      await api.scan.deleteJob(id);
      void loadFailed();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const deleteAllFailed = async () => {
    if (!window.confirm(`${failedJobs.length}개 실패 잡을 모두 삭제할까요?`)) return;
    setBusy(true);
    try {
      const r = await api.scan.bulkDeleteJobs("failed");
      setInfo(`${r.deleted}개 삭제됨`);
      void loadFailed();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const triggerBackup = async () => {
    setBusy(true);
    setError(null);
    setInfo(null);
    try {
      await api.backup.trigger();
      setInfo("백업을 시작했습니다. 진행 상태는 아래 목록에 표시됩니다.");
      setBackups(await api.backup.list());
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  if (!s) {
    return (
      <div className="modal-bg" onClick={onClose}>
        <div className="empty">
          {loadError ? `설정을 불러오지 못했습니다: ${loadError}` : "로딩 중..."}
        </div>
      </div>
    );
  }

  const update = (patch: Partial<AppSettings>) => setS({ ...s, ...patch });

  // 키 등록 상태만 갱신한다 — 전체를 다시 받으면 아직 저장하지 않은 입력이 사라진다.
  const reloadProviders = async () => {
    const { configured_api_providers } = await api.settings.get();
    setS((cur) => cur && { ...cur, configured_api_providers });
  };

  const save = async () => {
    setBusy(true);
    setError(null);
    setInfo(null);
    try {
      const r = await api.settings.put({
        eval_prompt: s.eval_prompt,
        documentary_prompt: s.documentary_prompt,
        library_min_score: s.library_min_score,
        eval_max_workers: s.eval_max_workers,
        scan_local_paths: s.scan_local_paths,
        scan_dsm_paths: s.scan_dsm_paths,
        external_allow_send: s.external_allow_send,
        external_strip_exif: s.external_strip_exif,
        external_default_model: s.external_default_model,
        backup_auto_days: s.backup_auto_days,
      });
      setInfo(
        r.prompt_rescored
          ? "저장됨. prompt 변경 → 백그라운드 재평가 중"
          : "저장됨",
      );
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const scanAll = async () => {
    setBusy(true);
    setError(null);
    setInfo(null);
    try {
      const r = await api.settings.scanSaved();
      setInfo(
        `스캔 시작됨 — 로컬 ${r.started.local}개, NAS ${r.started.dsm}개`,
      );
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="modal-bg" onClick={onClose}>
      <div
        className="modal"
        style={{
          maxWidth: 720,
          flexDirection: "column",
          padding: 24,
          maxHeight: "90vh",
          overflowY: "auto",
        }}
        onClick={(e) => e.stopPropagation()}
      >
        <h2 style={{ margin: "0 0 16px 0", fontSize: 18 }}>설정</h2>

        <Section title="라이브러리">
          <label style={{ color: "var(--text-dim)", fontSize: 12 }}>
            기본 표시 임계값 (0–100, 소수점 3자리). 라이브러리에서 이 점수 이상만 표시.
          </label>
          <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
            <input
              type="number"
              min={0}
              max={100}
              step={0.001}
              value={s.library_min_score}
              onChange={(e) =>
                update({
                  library_min_score: clamp(
                    parseFloat(e.target.value) || 0,
                    0,
                    100,
                  ),
                })
              }
              style={{ width: 120 }}
            />
            <input
              type="range"
              min={0}
              max={100}
              step={1}
              value={s.library_min_score}
              onChange={(e) =>
                update({ library_min_score: parseFloat(e.target.value) })
              }
              style={{ flex: 1 }}
            />
            <span style={{ color: "var(--text-dim)", fontSize: 11, minWidth: 80 }}>
              기본 {s.default_library_min_score}
            </span>
          </div>
          <ScoreDistributionChart threshold={s.library_min_score} />
        </Section>

        <Section title="동시 평가 워커 수">
          <p style={{ color: "var(--text-dim)", fontSize: 12, margin: "0 0 8px 0" }}>
            평가 큐를 처리하는 백그라운드 워커 수. 단일 GPU에서 NAS 다운로드와 GPU 추론을
            오버랩하기 위함이며, 2가 sweet spot입니다 (단일 GPU + I/O 병렬).
            너무 크면 VRAM/메모리 압박, 너무 작으면 다운로드 대기로 GPU가 놉니다.
            <br />
            <strong>변경 후 서버 재시작</strong>이 필요합니다 (현재 워커는 그대로 동작).
          </p>
          <input
            type="number"
            min={1}
            max={s.max_allowed_workers}
            value={s.eval_max_workers}
            onChange={(e) =>
              update({ eval_max_workers: parseInt(e.target.value, 10) || 1 })
            }
            style={{ width: 120 }}
          />
          <span style={{ color: "var(--text-dim)", fontSize: 11, marginLeft: 8 }}>
            기본 {s.default_eval_max_workers} / 최대 {s.max_allowed_workers}
          </span>
        </Section>

        <ReembedSection />

        <Section title="평가 prompt">
          <p style={{ color: "var(--text-dim)", fontSize: 12, margin: "0 0 8px 0" }}>
            SigLIP 2(재임베딩 전 사진은 CLIP)가 이 prompt와 사진을 비교해 0–100점을
            부여합니다. 영어로 쓰는 게 정확합니다. 저장 시 기존 임베딩으로 즉시 재평가됩니다.
          </p>
          <textarea
            value={s.eval_prompt}
            onChange={(e) => update({ eval_prompt: e.target.value })}
            rows={4}
            style={textareaStyle}
          />
          <button
            type="button"
            className="ghost"
            style={{ marginTop: 6, alignSelf: "flex-start" }}
            onClick={() => update({ eval_prompt: s.default_eval_prompt })}
          >
            기본값으로 복원
          </button>
        </Section>

        <Section title="다큐멘터리 prompt">
          <p style={{ color: "var(--text-dim)", fontSize: 12, margin: "0 0 8px 0" }}>
            다큐멘터리 점수(DOC)의 기준입니다. 저장 시 기존 임베딩으로 즉시 재평가됩니다.
          </p>
          <textarea
            value={s.documentary_prompt}
            onChange={(e) => update({ documentary_prompt: e.target.value })}
            rows={4}
            style={textareaStyle}
          />
          <button
            type="button"
            className="ghost"
            style={{ marginTop: 6, alignSelf: "flex-start" }}
            onClick={() => update({ documentary_prompt: s.default_documentary_prompt })}
          >
            기본값으로 복원
          </button>
        </Section>

        <Section title={`로컬 스캔된 폴더 (${scannedPaths.local.length})`}>
          <p style={{ color: "var(--text-dim)", fontSize: 12, margin: "0 0 8px 0" }}>
            현재 라이브러리 사진의 로컬 부모 폴더 자동 도출. 새 폴더는 헤더의 "로컬 스캔" 버튼으로 추가.
          </p>
          <ScannedList items={scannedPaths.local} onDeleted={reloadScannedPaths} />
        </Section>

        <Section title={`NAS (DSM) 스캔된 폴더 (${scannedPaths.dsm.length})`}>
          <p style={{ color: "var(--text-dim)", fontSize: 12, margin: "0 0 8px 0" }}>
            현재 라이브러리 사진의 NAS 부모 폴더 자동 도출. 새 폴더는 헤더의 "NAS 스캔" 버튼으로 추가.
            "저장된 폴더 모두 스캔"은 이 폴더들의 최상위 조상만 walk (중복 제거).
          </p>
          <ScannedList items={scannedPaths.dsm} onDeleted={reloadScannedPaths} />
        </Section>

        <Section title="자동 재스캔 폴더">
          <p style={{ color: "var(--text-dim)", fontSize: 12, margin: "0 0 8px 0" }}>
            하루에 한 번 하위 폴더까지 훑어 새로 생긴 폴더와 사진을 찾습니다. 직접 스캔한 폴더가
            자동으로 추가됩니다. 한 줄에 하나씩 적고, 원하지 않는 줄은 지운 뒤 저장하세요. 위
            목록의 폴더는 여기 없어도 항상 다시 확인합니다.
          </p>
          <PathListEditor
            label="NAS"
            paths={s.scan_dsm_paths}
            onChange={(scan_dsm_paths) => update({ scan_dsm_paths })}
          />
          <PathListEditor
            label="로컬"
            paths={s.scan_local_paths}
            onChange={(scan_local_paths) => update({ scan_local_paths })}
          />
        </Section>

        {excluded.length > 0 && (
          <Section title={`제외된 사진 (${excluded.reduce((n, f) => n + f.count, 0)})`}>
            <p style={{ color: "var(--text-dim)", fontSize: 12, margin: "0 0 8px 0" }}>
              라이브러리에서 지운 사진입니다. 원본은 그대로 있고 재스캔에서 건너뜁니다. 되돌리면
              폴더를 다시 스캔해 새로 평가합니다 (이전 점수·포트폴리오는 복구되지 않음).
            </p>
            <div style={{ maxHeight: 200, overflowY: "auto", fontSize: 12 }}>
              {excluded.map((f) => (
                <div
                  key={`${f.nas_id}|${f.path}`}
                  style={{ display: "flex", gap: 8, padding: "4px 10px", alignItems: "center" }}
                >
                  <span style={{ flex: 1, wordBreak: "break-all" }}>{f.path}</span>
                  <span style={{ color: "var(--text-dim)" }}>{f.count}장</span>
                  <button
                    className="ghost"
                    style={{ padding: "2px 8px", fontSize: 10 }}
                    disabled={busy}
                    onClick={() => restoreExcluded(f.nas_id, f.path)}
                  >
                    되돌리기
                  </button>
                </div>
              ))}
            </div>
          </Section>
        )}

        <Section title={`실패한 스캔 (${failedJobs.length})`}>
          <p style={{ color: "var(--text-dim)", fontSize: 12, margin: "0 0 8px 0" }}>
            서버는 30분마다 실패한 스캔을 자동 재시도합니다. 즉시 재시도하려면 아래 버튼.
          </p>
          <div style={{ display: "flex", gap: 8, marginBottom: 8 }}>
            <button onClick={retryAllFailed} disabled={busy || failedJobs.length === 0}>
              모두 재시도
            </button>
            <button
              className="ghost"
              onClick={deleteAllFailed}
              disabled={busy || failedJobs.length === 0}
              style={{ color: "var(--danger)" }}
            >
              모두 삭제
            </button>
          </div>
          {failedJobs.length === 0 ? (
            <div style={{ color: "var(--text-dim)", fontSize: 12 }}>실패한 스캔 없음</div>
          ) : (
            <div style={{ fontSize: 11, display: "flex", flexDirection: "column", gap: 4 }}>
              {failedJobs.map((j) => (
                <div
                  key={j.id}
                  style={{
                    display: "flex",
                    gap: 6,
                    padding: "6px 8px",
                    background: "var(--panel)",
                    borderRadius: 4,
                    alignItems: "center",
                  }}
                >
                  <span style={{ width: 30, color: "var(--text-dim)" }}>#{j.id}</span>
                  <span style={{ width: 90 }}>
                    {j.started_at ? new Date(j.started_at).toLocaleString("ko-KR") : "-"}
                  </span>
                  <span style={{ flex: 1, wordBreak: "break-all", color: "var(--danger)" }}>
                    <span style={{ color: "var(--text)" }}>{jobFolders(j)}</span> {j.error ?? ""}
                  </span>
                  <button
                    className="ghost"
                    onClick={() => retryOne(j.id)}
                    disabled={busy}
                    style={{ padding: "2px 8px", fontSize: 10 }}
                  >
                    재시도
                  </button>
                  <button
                    className="ghost"
                    onClick={() => deleteOne(j.id)}
                    disabled={busy}
                    style={{ padding: "2px 8px", fontSize: 10, color: "var(--danger)" }}
                  >
                    삭제
                  </button>
                </div>
              ))}
            </div>
          )}
        </Section>

        <Section title="외부 API (고급 평가)">
          <p style={{ color: "var(--text-dim)", fontSize: 12, margin: "0 0 10px 0" }}>
            Claude vision 등 외부 비전 모델로 사진별 자연어 리뷰. 사진 데이터가
            네트워크 외부로 전송됩니다.
          </p>

          <label style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 8 }}>
            <input
              type="checkbox"
              checked={s.external_allow_send}
              onChange={(e) => update({ external_allow_send: e.target.checked })}
            />
            <span style={{ fontSize: 13 }}>외부 전송 허용 (체크 안 하면 호출 차단)</span>
          </label>
          <label style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 12 }}>
            <input
              type="checkbox"
              checked={s.external_strip_exif}
              onChange={(e) => update({ external_strip_exif: e.target.checked })}
            />
            <span style={{ fontSize: 13 }}>전송 전 EXIF·GPS 제거 (권장 ON)</span>
          </label>

          <div style={{ marginBottom: 10, fontSize: 12 }}>
            <label style={{ display: "block", color: "var(--text-dim)", marginBottom: 4 }}>
              기본 모델
            </label>
            <select
              value={s.external_default_model}
              onChange={(e) => update({ external_default_model: e.target.value })}
              style={{ width: 280 }}
            >
              {models.map((m) => (
                <option key={m.id} value={m.id}>
                  [{m.provider}] {m.id} (in ${m.input_price_per_million}/M, out ${m.output_price_per_million}/M)
                </option>
              ))}
            </select>
          </div>

          <div style={{ display: "flex", flexDirection: "column", gap: 10, marginTop: 8 }}>
            <ApiKeyEditor
              provider="anthropic"
              label="Anthropic API 키"
              isSet={s.configured_api_providers.includes("anthropic")}
              placeholder="sk-ant-..."
              onChange={reloadProviders}
            />
            <ApiKeyEditor
              provider="openai"
              label="OpenAI API 키"
              isSet={s.configured_api_providers.includes("openai")}
              placeholder="sk-..."
              onChange={reloadProviders}
            />
            <ApiKeyEditor
              provider="google"
              label="Google Gemini API 키"
              isSet={s.configured_api_providers.includes("google")}
              placeholder="AIza..."
              onChange={reloadProviders}
            />
          </div>
        </Section>

        <PasswordSection />

        <Section title="DB 백업">
          <p style={{ color: "var(--text-dim)", fontSize: 12, margin: "0 0 8px 0" }}>
            평가·점수·포트폴리오가 담긴 DB를 NAS 계정의 홈 폴더(
            <code>/home/.photoarchive/backups</code>)에 복사합니다. NAS를 쓸 수 없으면 이 PC의{" "}
            <code>data/backups</code>에 저장합니다. 위치마다 최근 5개만 남기고 오래된 사본은
            지웁니다. 사진 원본은 백업 대상이 아닙니다.
          </p>
          <div style={{ display: "flex", gap: 12, alignItems: "center", fontSize: 12 }}>
            <button onClick={triggerBackup} disabled={busy || backupRunning}>
              {backupRunning ? "백업 중..." : "지금 백업"}
            </button>
            <label>
              자동 백업{" "}
              <select
                value={s.backup_auto_days}
                onChange={(e) => update({ backup_auto_days: Number(e.target.value) })}
              >
                <option value={0}>끔</option>
                <option value={1}>매일</option>
                <option value={7}>매주</option>
                <option value={30}>30일마다</option>
                {![0, 1, 7, 30].includes(s.backup_auto_days) && (
                  <option value={s.backup_auto_days}>{s.backup_auto_days}일마다</option>
                )}
              </select>
            </label>
          </div>
          {backups.length > 0 && (
            <div style={{ marginTop: 8, fontSize: 11, color: "var(--text-dim)" }}>
              {backups.slice(0, 5).map((b) => (
                <div key={b.id} style={{ display: "flex", gap: 8, padding: "3px 0" }}>
                  <span style={{ width: 30 }}>#{b.id}</span>
                  <span
                    style={{
                      width: 60,
                      color:
                        b.state === "done"
                          ? "var(--score-4)"
                          : b.state === "failed"
                          ? "var(--danger)"
                          : "var(--text-dim)",
                    }}
                  >
                    {b.state}
                  </span>
                  <span style={{ width: 80 }}>
                    {b.size_bytes ? `${(b.size_bytes / 1024 / 1024).toFixed(1)}MB` : "-"}
                  </span>
                  <span style={{ width: 60 }}>{b.photo_count ?? "-"}장</span>
                  <span style={{ flex: 1, wordBreak: "break-all" }}>
                    {b.nas_path ?? ""}{" "}
                    {b.error && <span style={{ color: "var(--danger)" }}>{b.error}</span>}
                  </span>
                </div>
              ))}
            </div>
          )}
        </Section>

        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            marginTop: 16,
            gap: 10,
          }}
        >
          <button className="ghost" onClick={scanAll} disabled={busy}>
            저장된 폴더 모두 스캔
          </button>
          <div style={{ display: "flex", gap: 8 }}>
            <button className="ghost" onClick={onClose} disabled={busy}>
              닫기
            </button>
            <button onClick={save} disabled={busy}>
              {busy ? "저장 중..." : "저장"}
            </button>
          </div>
        </div>
        {info && (
          <div style={{ color: "var(--score-4)", marginTop: 10, fontSize: 13 }}>
            {info}
          </div>
        )}
        {error && (
          <div style={{ color: "var(--danger)", marginTop: 10, fontSize: 13 }}>
            {error}
          </div>
        )}
      </div>
    </div>
  );
}

// "[{kind, path}]" → "폴더, 폴더" (경로 복구 잡은 표시를 붙인다)
function jobFolders(j: ScanJob): string {
  try {
    const items = JSON.parse(j.folders ?? "[]") as (string | { kind?: string; path: string })[];
    return items
      .map((it) =>
        typeof it === "string" ? it : (it.kind === "relocate" ? "[경로 복구] " : "") + it.path,
      )
      .join(", ");
  } catch {
    return j.folders ?? "";
  }
}

function PathListEditor({
  label,
  paths,
  onChange,
}: {
  label: string;
  paths: string[];
  onChange: (paths: string[]) => void;
}) {
  return (
    <label style={{ fontSize: 12, color: "var(--text-dim)" }}>
      {label}
      <textarea
        value={paths.join("\n")}
        onChange={(e) => onChange(e.target.value.split("\n"))}
        rows={Math.min(6, Math.max(2, paths.length + 1))}
        style={textareaStyle}
      />
    </label>
  );
}

function PasswordSection() {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [again, setAgain] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ text: string; ok: boolean } | null>(null);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (next !== again) {
      setMessage({ text: "새 비밀번호가 서로 다릅니다", ok: false });
      return;
    }
    setBusy(true);
    setMessage(null);
    try {
      await api.auth.changePassword(current, next);
      setCurrent("");
      setNext("");
      setAgain("");
      setMessage({ text: "비밀번호를 바꿨습니다. 다른 기기는 다시 로그인해야 합니다.", ok: true });
    } catch (err) {
      setMessage({ text: err instanceof Error ? err.message : String(err), ok: false });
    } finally {
      setBusy(false);
    }
  };

  return (
    <Section title="로그인 비밀번호">
      <form onSubmit={submit} style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
        <input
          type="password"
          autoComplete="current-password"
          placeholder="현재 비밀번호"
          value={current}
          onChange={(e) => setCurrent(e.target.value)}
        />
        <input
          type="password"
          autoComplete="new-password"
          placeholder="새 비밀번호 (8자 이상)"
          minLength={8}
          value={next}
          onChange={(e) => setNext(e.target.value)}
        />
        <input
          type="password"
          autoComplete="new-password"
          placeholder="새 비밀번호 확인"
          value={again}
          onChange={(e) => setAgain(e.target.value)}
        />
        <button type="submit" disabled={busy || !current || next.length < 8}>
          변경
        </button>
      </form>
      {message && (
        <span style={{ fontSize: 12, color: message.ok ? "var(--score-4)" : "var(--danger)" }}>
          {message.text}
        </span>
      )}
    </Section>
  );
}

function ReembedSection() {
  const [st, setSt] = useState<ReembedStatus | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let alive = true;
    const load = () =>
      api.eval
        .reembed()
        .then((r) => alive && setSt(r))
        .catch(() => {});
    load();
    const t = setInterval(load, 10_000);
    return () => {
      alive = false;
      clearInterval(t);
    };
  }, []);

  if (!st) return null;
  const total = st.done + st.remaining;
  const pct = total > 0 ? Math.floor((st.done / total) * 100) : 100;

  const toggle = async () => {
    setBusy(true);
    try {
      setSt(await api.eval.setReembed(!st.enabled));
    } catch (e) {
      window.alert(`실패: ${e instanceof Error ? e.message : e}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Section title="AI 모델 업그레이드 (SigLIP 2 재임베딩)">
      <p style={{ color: "var(--text-dim)", fontSize: 12, margin: "0 0 8px 0" }}>
        분류·태그·검색 모델을 CLIP에서 SigLIP 2로 바꿨습니다. 한국어 검색이 됩니다. 기존
        사진은 평가 큐가 비어 있을 때 백그라운드에서 NAS 썸네일로 다시 임베딩합니다. 끝나기
        전까지 아직 안 된 사진은 이전 모델로 검색·점수가 계산됩니다.
      </p>
      <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
        <div
          style={{
            flex: 1,
            height: 8,
            background: "var(--border)",
            borderRadius: 4,
            overflow: "hidden",
          }}
        >
          <div style={{ width: `${pct}%`, height: "100%", background: "var(--accent)" }} />
        </div>
        <span style={{ fontSize: 12, minWidth: 170 }}>
          {st.done.toLocaleString()} / {total.toLocaleString()} ({pct}%)
          {st.remaining === 0 ? " 완료" : ""}
        </span>
        {st.remaining > 0 && (
          <button className="ghost" disabled={busy} onClick={toggle}>
            {st.enabled ? "일시정지" : "재개"}
          </button>
        )}
      </div>
      {st.failed_this_run > 0 && (
        <span style={{ color: "var(--text-dim)", fontSize: 11 }}>
          원본을 읽지 못해 건너뛴 사진 {st.failed_this_run.toLocaleString()}장 (서버 재시작 시 다시 시도)
        </span>
      )}
    </Section>
  );
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <section
      style={{
        background: "var(--panel-2)",
        border: "1px solid var(--border)",
        borderRadius: 8,
        padding: 14,
        marginBottom: 12,
        display: "flex",
        flexDirection: "column",
        gap: 6,
      }}
    >
      <h3 style={{ margin: 0, fontSize: 14, fontWeight: 600 }}>{title}</h3>
      {children}
    </section>
  );
}

function ScannedList({
  items,
  onDeleted,
}: {
  items: { nas_id: string; path: string; photo_count: number }[];
  onDeleted: () => void;
}) {
  const [busyPath, setBusyPath] = useState<string | null>(null);

  const remove = async (
    nasId: string,
    path: string,
    photoCount: number,
  ) => {
    if (
      !window.confirm(
        `"${path}" 폴더에 직접 들어 있는 사진 ${photoCount}장을 라이브러리에서 제거합니다. ` +
          "하위 폴더의 사진은 그대로 둡니다.\n\n" +
          "DB 레코드(평가/임베딩/썸네일/태그/포트폴리오 항목)만 삭제 — 원본 파일은 보존됩니다.\n" +
          "다시 스캔해도 등록되지 않습니다. 되돌리려면 아래 '제외된 사진'을 이용하세요.",
      )
    )
      return;
    setBusyPath(path);
    try {
      const r = await api.settings.deleteScannedFolder(nasId, path);
      onDeleted();
      window.alert(
        `삭제됨: 경로 ${r.deleted_paths}개 · 사진 ${r.deleted_photos}장 (원본 보존)`,
      );
    } catch (e) {
      window.alert(`실패: ${e instanceof Error ? e.message : e}`);
    } finally {
      setBusyPath(null);
    }
  };

  if (items.length === 0) {
    return (
      <div style={{ color: "var(--text-dim)", fontSize: 12 }}>
        스캔된 사진 없음 — 헤더의 스캔 버튼으로 시작하세요.
      </div>
    );
  }
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 4,
        fontSize: 12,
        maxHeight: 280,
        overflowY: "auto",
      }}
    >
      {items.map((it) => {
        const busy = busyPath === it.path;
        return (
          <div
            key={it.path}
            style={{
              display: "flex",
              justifyContent: "space-between",
              gap: 8,
              padding: "6px 10px",
              background: "var(--panel)",
              borderRadius: 4,
              alignItems: "center",
              opacity: busy ? 0.5 : 1,
            }}
          >
            <span style={{ flex: 1, wordBreak: "break-all" }}>{it.path}</span>
            <span style={{ color: "var(--text-dim)", whiteSpace: "nowrap" }}>
              {it.photo_count}장
            </span>
            <button
              type="button"
              className="ghost"
              onClick={() => remove(it.nas_id, it.path, it.photo_count)}
              disabled={busy || busyPath !== null}
              title="이 폴더의 사진을 라이브러리에서 제거 (원본 파일은 보존)"
              style={{
                padding: "2px 8px",
                fontSize: 10,
                color: "var(--danger)",
              }}
            >
              {busy ? "삭제 중..." : "삭제"}
            </button>
          </div>
        );
      })}
    </div>
  );
}


function ApiKeyEditor({
  provider,
  label,
  isSet,
  onChange,
  placeholder,
}: {
  provider: string;
  label: string;
  isSet: boolean;
  onChange: () => Promise<void>;
  placeholder?: string;
}) {
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);

  const save = async () => {
    if (!draft.trim()) return;
    setBusy(true);
    try {
      await api.settings.putApiKey(provider, draft.trim());
      setDraft("");
      await onChange();
    } catch (e) {
      window.alert(`키를 저장하지 못했습니다: ${e instanceof Error ? e.message : e}`);
    } finally {
      setBusy(false);
    }
  };
  const clear = async () => {
    if (!window.confirm(`${provider} 키를 키체인에서 제거할까요?`)) return;
    setBusy(true);
    try {
      await api.settings.deleteApiKey(provider);
      await onChange();
    } catch (e) {
      window.alert(`키를 제거하지 못했습니다: ${e instanceof Error ? e.message : e}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div>
      <label style={{ display: "block", color: "var(--text-dim)", fontSize: 12, marginBottom: 4 }}>
        {label} {isSet && <span style={{ color: "var(--score-4)" }}>● 등록됨 (키체인)</span>}
      </label>
      <div style={{ display: "flex", gap: 6 }}>
        <input
          type="password"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder={isSet ? "(저장됨 — 새 키로 교체하려면 입력)" : (placeholder ?? "")}
          style={{ flex: 1 }}
          autoComplete="off"
        />
        <button onClick={save} disabled={busy || !draft.trim()}>저장</button>
        {isSet && (
          <button className="ghost" onClick={clear} disabled={busy} style={{ color: "var(--danger)" }}>
            제거
          </button>
        )}
      </div>
    </div>
  );
}

function clamp(v: number, lo: number, hi: number): number {
  return Math.max(lo, Math.min(hi, v));
}

function ScoreDistributionChart({ threshold }: { threshold: number }) {
  const [data, setData] = useState<{
    edges: number[];
    counts: number[];
    total: number;
    unscored: number;
    min: number | null;
    max: number | null;
    mean: number | null;
  } | null>(null);

  useEffect(() => {
    void api.photos
      .scoreDistribution(20)
      .then(setData)
      .catch(() => setData(null));
  }, []);

  if (!data) {
    return (
      <div style={{ marginTop: 10, fontSize: 11, color: "var(--text-dim)" }}>
        분포 로딩 중...
      </div>
    );
  }
  if (data.total === 0) {
    return (
      <div style={{ marginTop: 10, fontSize: 11, color: "var(--text-dim)" }}>
        평가된 사진이 없어 분포를 표시할 수 없습니다.
      </div>
    );
  }

  const maxCount = Math.max(...data.counts, 1);
  const aboveThreshold = data.counts.reduce((acc, c, i) => {
    const lo = data.edges[i];
    const hi = data.edges[i + 1];
    if (lo >= threshold) return acc + c;
    if (hi <= threshold) return acc;
    // 부분 구간 — 비례 배분 (근사)
    const frac = (hi - threshold) / (hi - lo);
    return acc + Math.round(c * frac);
  }, 0);

  return (
    <div style={{ marginTop: 12 }}>
      <div
        style={{
          fontSize: 11,
          color: "var(--text-dim)",
          marginBottom: 4,
          display: "flex",
          justifyContent: "space-between",
        }}
      >
        <span>점수 분포 ({data.total}장 평가됨{data.unscored > 0 ? ` · 미평가 ${data.unscored}` : ""})</span>
        <span>
          <strong style={{ color: "var(--score-4)" }}>{aboveThreshold}장</strong>{" "}
          ≥ {threshold.toFixed(1)} (
          {((aboveThreshold / data.total) * 100).toFixed(1)}%)
        </span>
      </div>
      <div
        style={{
          position: "relative",
          background: "var(--panel)",
          border: "1px solid var(--border)",
          borderRadius: 6,
          padding: "8px 8px 18px 8px",
          height: 130,
        }}
      >
        <div
          style={{
            display: "flex",
            alignItems: "flex-end",
            gap: 1,
            height: "100%",
          }}
        >
          {data.counts.map((c, i) => {
            const lo = data.edges[i];
            const hi = data.edges[i + 1];
            const pct = (c / maxCount) * 100;
            const bin = Math.max(1, Math.min(5, Math.floor(lo / 20) + 1));
            const dim = hi <= threshold;
            return (
              <div
                key={i}
                title={`${lo.toFixed(1)}–${hi.toFixed(1)}: ${c}장`}
                style={{
                  flex: 1,
                  height: `${pct}%`,
                  minHeight: c > 0 ? 2 : 0,
                  background: `var(--score-${bin})`,
                  opacity: dim ? 0.3 : 1,
                  borderRadius: "2px 2px 0 0",
                  transition: "opacity 0.15s",
                }}
              />
            );
          })}
        </div>
        {/* 임계값 마커 */}
        <div
          style={{
            position: "absolute",
            top: 4,
            bottom: 18,
            left: `calc(8px + ${(threshold / 100) * 100}% - ${(threshold / 100) * 16}px)`,
            width: 1,
            background: "var(--accent)",
            pointerEvents: "none",
          }}
        />
        {/* x축 라벨 */}
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            position: "absolute",
            left: 8,
            right: 8,
            bottom: 2,
            fontSize: 9,
            color: "var(--text-dim)",
          }}
        >
          <span>0</span>
          <span>25</span>
          <span>50</span>
          <span>75</span>
          <span>100</span>
        </div>
      </div>
      {data.min !== null && data.max !== null && data.mean !== null && (
        <div
          style={{
            marginTop: 4,
            fontSize: 10,
            color: "var(--text-dim)",
            display: "flex",
            gap: 12,
          }}
        >
          <span>최저 {data.min.toFixed(2)}</span>
          <span>평균 {data.mean.toFixed(2)}</span>
          <span>최고 {data.max.toFixed(2)}</span>
        </div>
      )}
    </div>
  );
}

const textareaStyle: React.CSSProperties = {
  background: "var(--panel)",
  color: "var(--text)",
  border: "1px solid var(--border)",
  borderRadius: 6,
  padding: 10,
  font: "inherit",
  resize: "vertical",
};
