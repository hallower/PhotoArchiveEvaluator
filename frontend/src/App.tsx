import { useEffect, useState } from "react";
import { api, ApiError, setUnauthorizedHandler, type AuthStatus } from "./api";
import { LoginPage } from "./pages/LoginPage";
import { LibraryPage } from "./pages/LibraryPage";

export default function App() {
  const [authStatus, setAuthStatus] = useState<AuthStatus | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.auth
      .status()
      .then(setAuthStatus)
      .catch((e: ApiError) => setError(e.detail || e.message));
  }, []);

  // 사용 중에 세션이 만료되면 로그인 화면으로. (그대로 두면 썸네일이 전부 실패해
  // '원본을 찾지 못한 사진' 안내가 잘못 뜨고 목록이 조용히 멈춘다.)
  useEffect(() => {
    setUnauthorizedHandler(() =>
      setAuthStatus((cur) =>
        cur && cur.authenticated ? { authenticated: false, setup_required: false } : cur,
      ),
    );
    return () => setUnauthorizedHandler(null);
  }, []);

  if (error) {
    return <div className="empty">백엔드 연결 실패: {error}</div>;
  }
  if (!authStatus) {
    return <div className="empty">로딩 중...</div>;
  }

  if (!authStatus.authenticated) {
    return (
      <LoginPage
        setupRequired={authStatus.setup_required}
        onSuccess={() => api.auth.status().then(setAuthStatus)}
      />
    );
  }

  return (
    <LibraryPage
      onLogout={async () => {
        await api.auth.logout();
        setAuthStatus(await api.auth.status());
      }}
    />
  );
}
