import { useState } from "react";
import { api, ApiError } from "../api";

export function LoginPage({
  setupRequired,
  onSuccess,
}: {
  setupRequired: boolean;
  onSuccess: () => void;
}) {
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      if (setupRequired) {
        if (password.length < 8) {
          setError("8자 이상 입력해 주세요.");
          return;
        }
        await api.auth.setup(password);
      } else {
        await api.auth.login(password);
      }
      onSuccess();
    } catch (e) {
      let msg = e instanceof ApiError ? e.detail || e.message : String(e);
      if (e instanceof ApiError) {
        if (e.status === 401) msg = "비밀번호가 올바르지 않습니다.";
        else if (e.status === 429)
          msg = "로그인 실패가 너무 많습니다. 15분쯤 뒤에 다시 시도해 주세요.";
        else if (e.status === 403)
          msg = "처음 설정은 서버가 실행 중인 이 컴퓨터(http://localhost)에서만 할 수 있습니다.";
      }
      setError(msg);
    } finally {
      setBusy(false);
    }
  };

  return (
    <form className="center-panel" onSubmit={submit}>
      <h2>{setupRequired ? "초기 비밀번호 설정" : "로그인"}</h2>
      <p style={{ color: "var(--text-dim)", fontSize: 12, marginTop: -8 }}>
        {setupRequired
          ? "처음 사용 시 8자 이상 비밀번호를 설정합니다. 이후 로그인에 사용됩니다."
          : "Photo Archive Evaluator"}
      </p>
      <div className="form-row">
        <label>비밀번호</label>
        <input
          type="password"
          value={password}
          onChange={(e) => setPassword(e.target.value)}
          autoFocus
          autoComplete={setupRequired ? "new-password" : "current-password"}
        />
      </div>
      <div className="actions">
        <button type="submit" disabled={busy || !password}>
          {busy ? "처리 중..." : setupRequired ? "설정" : "로그인"}
        </button>
      </div>
      {error && <div className="error">{error}</div>}
    </form>
  );
}
