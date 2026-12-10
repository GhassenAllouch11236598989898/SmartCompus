"use client";

import Link from "next/link";
import { useEffect, useMemo, useState } from "react";
import { FormationSummary, STUDY_MODES, clean, duration, fetchFormations } from "../lib/api";

type Props = { limit?: number; filters?: boolean };

export default function FormationsGrid({ limit, filters = false }: Props) {
  const [items, setItems] = useState<FormationSummary[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [type, setType] = useState<string>("all");
  const [query, setQuery] = useState("");

  useEffect(() => {
    fetchFormations()
      .then(setItems)
      .catch(() => setFailed(true));
  }, []);

  const types = useMemo(() => {
    const map = new Map<string, string>();
    items?.forEach((f) => map.set(f.program_type.code, f.program_type.label));
    return [...map.entries()];
  }, [items]);

  const visible = useMemo(() => {
    const q = query.trim().toLowerCase();
    const list = (items ?? []).filter(
      (f) =>
        (type === "all" || f.program_type.code === type) &&
        (!q || `${f.title} ${f.summary ?? ""}`.toLowerCase().includes(q)),
    );
    return limit ? list.slice(0, limit) : list;
  }, [items, type, query, limit]);

  if (failed) {
    return <p className="notice">Les formations ne sont pas disponibles pour le moment. Réessaie dans quelques instants.</p>;
  }

  return (
    <>
      {filters && items && (
        <div className="filters">
          <div className="chips" role="group" aria-label="Type de formation">
            <button type="button" className={`chip ${type === "all" ? "on" : ""}`} onClick={() => setType("all")}>
              Toutes
            </button>
            {types.map(([code, label]) => (
              <button key={code} type="button" className={`chip ${type === code ? "on" : ""}`} onClick={() => setType(code)}>
                {label}
              </button>
            ))}
          </div>
          <input
            className="search"
            type="search"
            placeholder="Rechercher une formation…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            aria-label="Rechercher une formation"
          />
        </div>
      )}

      <div className="cards">
        {items === null &&
          Array.from({ length: limit ?? 3 }, (_, i) => <div key={i} className="card skeleton" aria-hidden="true" />)}
        {visible.map((f) => (
          <Link key={f.id} href={`/formations/${f.id}`} className="card formation-card">
            <span className="badge">{f.program_type.label}</span>
            <h3>{clean(f.title)}</h3>
            <p>{clean(f.summary)}</p>
            <div className="card-meta">
              <span>{duration(f)}</span>
              {f.study_mode && <span>{STUDY_MODES[f.study_mode] ?? f.study_mode}</span>}
            </div>
            <span className="link-arrow">Voir le détail →</span>
          </Link>
        ))}
        {items && visible.length === 0 && <p className="notice">Aucune formation ne correspond à ta recherche.</p>}
      </div>
    </>
  );
}
