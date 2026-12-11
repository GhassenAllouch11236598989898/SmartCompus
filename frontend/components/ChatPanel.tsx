"use client";

import { FormEvent, ReactNode, useCallback, useEffect, useRef, useState } from "react";
import { API_URL } from "../lib/api";
import { SendIcon } from "./QuickAsk";

// Chat branché sur l'API /api/v1/chat (dialogue multi-tours avec le LLM).
// Session visiteur : POST /api/v1/sessions, puis en-tête X-Session-Token.

type Sender = "user" | "assistant";
type ChatMessage = { sequence: number; sender: Sender; content: string };
type Memory = { profile: Record<string, string | string[]>; turns: number };
type ChatReply = { user_message: ChatMessage; reply: ChatMessage; memory: Memory };

const TOKEN_KEY = "smartcampus.chat.session";

const PROFILE_LABELS: Record<string, string> = {
  niveau: "Niveau",
  section_bac: "Section du bac",
  moyenne: "Moyenne",
  interets: "Centres d'intérêt",
  preferences: "Préférences",
  contraintes: "Contraintes",
  objectif: "Projet",
  formations_evoquees: "Formations évoquées",
};

const SUGGESTIONS = [
  "Quelles formations proposez-vous ?",
  "Quels sont les frais de scolarité ?",
  "aslema, 9rit bac maths w jebt 15, chnowa tnasa7ni ?",
  "شنية شروط القبول في الهندسة ؟",
];

async function errorMessage(res: Response): Promise<string> {
  if (res.status === 503) return "L'assistant est momentanément indisponible. Réessaie dans un instant.";
  try {
    const body = await res.json();
    return body?.error?.message ?? "Une erreur est survenue.";
  } catch {
    return "Une erreur est survenue.";
  }
}

/** Rendu léger des réponses : gras (**…**), listes et paragraphes. */
function inline(text: string): ReactNode[] {
  return text.split(/(\*\*[^*]+\*\*)/g).map((part, i) =>
    part.startsWith("**") && part.endsWith("**") ? <strong key={i}>{part.slice(2, -2)}</strong> : part,
  );
}

function RichText({ text }: { text: string }) {
  const blocks: ReactNode[] = [];
  let list: { ordered: boolean; items: string[] } | null = null;
  const flush = () => {
    if (!list) return;
    const Tag = list.ordered ? "ol" : "ul";
    blocks.push(<Tag key={blocks.length}>{list.items.map((it, i) => <li key={i}>{inline(it)}</li>)}</Tag>);
    list = null;
  };
  for (const raw of text.split("\n")) {
    const line = raw.trim();
    const m = line.match(/^(\d+[.)]|[-*•])\s+(.*)$/);
    if (m) {
      const ordered = /\d/.test(m[1]);
      if (!list || list.ordered !== ordered) {
        flush();
        list = { ordered, items: [] };
      }
      list.items.push(m[2]);
    } else {
      flush();
      if (line) blocks.push(<p key={blocks.length}>{inline(line)}</p>);
    }
  }
  flush();
  return <>{blocks}</>;
}

export default function ChatPanel() {
  const [token, setToken] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [memory, setMemory] = useState<Memory | null>(null);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const initialQuestion = useRef<string | null>(null);

  const startSession = useCallback(async () => {
    setError(null);
    try {
      const res = await fetch(`${API_URL}/api/v1/sessions`, { method: "POST" });
      if (!res.ok) throw new Error(await errorMessage(res));
      const body = await res.json();
      localStorage.setItem(TOKEN_KEY, body.session_token);
      setToken(body.session_token);
      setMessages([]);
      setMemory(null);
    } catch {
      setError("Impossible de joindre l'assistant pour le moment.");
    }
  }, []);

  // Question venue de l'accueil ou d'une fiche formation (?q=…), puis reprise de la conversation.
  useEffect(() => {
    const url = new URL(window.location.href);
    const q = url.searchParams.get("q");
    if (q) {
      initialQuestion.current = q;
      url.searchParams.delete("q");
      window.history.replaceState(null, "", url.pathname);
    }

    const saved = localStorage.getItem(TOKEN_KEY);
    if (!saved) {
      void startSession();
      return;
    }
    const headers = { "X-Session-Token": saved };
    Promise.all([
      fetch(`${API_URL}/api/v1/chat/messages`, { headers }),
      fetch(`${API_URL}/api/v1/chat/memoire`, { headers }),
    ])
      .then(async ([h, m]) => {
        if (!h.ok || !m.ok) throw new Error("session expirée");
        setMessages((await h.json()).messages);
        setMemory(await m.json());
        setToken(saved);
      })
      .catch(() => void startSession());
  }, [startSession]);

  useEffect(() => {
    const el = scrollRef.current;
    if (el) el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  }, [messages, sending]);

  const send = useCallback(
    async (text: string) => {
      const content = text.trim();
      if (!content || !token || sending) return;
      setSending(true);
      setError(null);
      setInput("");
      const pending: ChatMessage = { sequence: -1, sender: "user", content };
      setMessages((prev) => [...prev, pending]);
      try {
        const res = await fetch(`${API_URL}/api/v1/chat/messages`, {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Session-Token": token },
          body: JSON.stringify({ content }),
        });
        if (res.status === 401) {
          localStorage.removeItem(TOKEN_KEY);
          throw new Error("Ta session a expiré. Clique sur « Nouvelle discussion ».");
        }
        if (!res.ok) throw new Error(await errorMessage(res));
        const body: ChatReply = await res.json();
        setMessages((prev) => [...prev.filter((m) => m !== pending), body.user_message, body.reply]);
        setMemory(body.memory);
      } catch (e) {
        setMessages((prev) => prev.filter((m) => m !== pending));
        setInput(content);
        setError(e instanceof Error ? e.message : "Erreur réseau.");
      } finally {
        setSending(false);
      }
    },
    [token, sending],
  );

  useEffect(() => {
    if (token && initialQuestion.current) {
      const q = initialQuestion.current;
      initialQuestion.current = null;
      void send(q);
    }
  }, [token, send]);

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    void send(input);
  }

  const profile = Object.entries(memory?.profile ?? {}).filter(([, v]) => (Array.isArray(v) ? v.length > 0 : Boolean(v)));

  return (
    <div className="chat-layout">
      <section className="chat-card" aria-label="Discussion avec l'assistant">
        <header className="chat-head">
          <span className="avatar" aria-hidden="true">IIT</span>
          <div>
            <b>Assistant d&apos;orientation</b>
            <small><span className={`dot ${token ? "on" : ""}`} aria-hidden="true" /> {token ? "En ligne" : "Connexion…"}</small>
          </div>
          <button className="btn btn-outline btn-sm" type="button" onClick={() => void startSession()} disabled={sending}>
            Nouvelle discussion
          </button>
        </header>

        <div className="chat-messages" ref={scrollRef} aria-live="polite">
          {messages.length === 0 && !sending && (
            <div className="chat-welcome">
              <h2>Bonjour 👋</h2>
              <p>
                Je réponds à tes questions sur les formations de l&apos;IIT : programmes, frais, conditions d&apos;admission
                et débouchés. Tu peux m&apos;écrire en français, en tunisien ou en Arabizi.
              </p>
              <div className="chips center">
                {SUGGESTIONS.map((s) => (
                  <button key={s} type="button" className="chip" onClick={() => void send(s)} disabled={!token} dir="auto">
                    {s}
                  </button>
                ))}
              </div>
            </div>
          )}
          {messages.map((m, i) => (
            <div key={`${m.sequence}-${i}`} className={`msg ${m.sender}`}>
              {m.sender === "assistant" && <span className="avatar sm" aria-hidden="true">IIT</span>}
              <div className="bubble" dir="auto">
                {m.sender === "assistant" ? <RichText text={m.content} /> : m.content}
              </div>
            </div>
          ))}
          {sending && (
            <div className="msg assistant">
              <span className="avatar sm" aria-hidden="true">IIT</span>
              <div className="bubble typing" aria-label="L'assistant écrit">
                <span /><span /><span />
              </div>
            </div>
          )}
        </div>

        {error && <p className="chat-error" role="alert">{error}</p>}
        <form className="chat-form" onSubmit={onSubmit}>
          <input
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="Écris ton message…"
            maxLength={2000}
            dir="auto"
            disabled={!token}
            aria-label="Message"
          />
          <button className="btn btn-primary" type="submit" disabled={!token || sending || !input.trim()} aria-label="Envoyer">
            <SendIcon />
          </button>
        </form>
      </section>

      <aside className="profile-card" aria-label="Ton profil">
        <h3>Ton profil</h3>
        {profile.length === 0 ? (
          <p className="muted">
            Parle-moi de ton bac, de ta moyenne et de ce qui t&apos;intéresse : je m&apos;en souviendrai pour mieux te conseiller.
          </p>
        ) : (
          <dl>
            {profile.map(([key, value]) => (
              <div key={key}>
                <dt>{PROFILE_LABELS[key] ?? key}</dt>
                <dd>{Array.isArray(value) ? value.join(", ") : value}</dd>
              </div>
            ))}
          </dl>
        )}
      </aside>
    </div>
  );
}
