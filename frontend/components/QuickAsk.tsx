"use client";

import { FormEvent, useState } from "react";
import { useRouter } from "next/navigation";

const SUGGESTIONS = [
  "Quels sont les frais de la licence en informatique ?",
  "9rit bac maths w jebt 14, chnowa tnasa7ni ?",
  "Comment accéder au cycle ingénieur ?",
];

export default function QuickAsk() {
  const router = useRouter();
  const [q, setQ] = useState("");

  function go(text: string) {
    const t = text.trim();
    router.push(t ? `/chat?q=${encodeURIComponent(t)}` : "/chat");
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    go(q);
  }

  return (
    <div className="quick-ask">
      <div className="quick-ask-head">
        <span className="avatar" aria-hidden="true">IIT</span>
        <div>
          <b>Assistant d&apos;orientation</b>
          <small>Français · Tunisien · Arabizi</small>
        </div>
      </div>
      <p className="quick-ask-bubble">Bonjour 👋 Quelle formation t&apos;intéresse ? Pose-moi ta question.</p>
      <form className="quick-ask-form" onSubmit={onSubmit}>
        <input
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="Écris ta question…"
          dir="auto"
          maxLength={2000}
          aria-label="Ta question"
        />
        <button className="btn btn-primary" type="submit" aria-label="Envoyer">
          <SendIcon />
        </button>
      </form>
      <div className="chips">
        {SUGGESTIONS.map((s) => (
          <button key={s} type="button" className="chip" onClick={() => go(s)} dir="auto">
            {s}
          </button>
        ))}
      </div>
    </div>
  );
}

export function SendIcon() {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M22 2 11 13" />
      <path d="M22 2 15 22l-4-9-9-4 20-7z" />
    </svg>
  );
}
