import { useEffect, useRef } from "react";

// 열린 모달들의 Esc 처리기 스택. Esc는 가장 위(마지막에 열린) 모달 하나만 닫는다.
// 각 모달이 window에 따로 keydown을 걸면 Esc 한 번에 겹친 모달이 모두 닫혔다.
const stack: Array<{ current: () => void }> = [];

function onKeyDown(e: KeyboardEvent) {
  if (e.key !== "Escape" || stack.length === 0) return;
  e.preventDefault();
  stack[stack.length - 1].current();
}

export function useEscape(onEscape: () => void): void {
  const ref = useRef(onEscape);
  ref.current = onEscape;
  useEffect(() => {
    const entry = ref;
    if (stack.length === 0) window.addEventListener("keydown", onKeyDown);
    stack.push(entry);
    return () => {
      const i = stack.lastIndexOf(entry);
      if (i >= 0) stack.splice(i, 1);
      if (stack.length === 0) window.removeEventListener("keydown", onKeyDown);
    };
  }, []);
}
