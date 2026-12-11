"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import {
  AdmissionCondition,
  CONDITION_KINDS,
  FEE_TYPES,
  Fee,
  FormationDetail,
  LANGUAGES,
  STUDY_MODES,
  clean,
  duration,
  fetchConditions,
  fetchFees,
  fetchFormation,
  money,
} from "../lib/api";

/** Ne garde que l'année académique la plus récente. */
function latest<T extends { academic_year: string }>(rows: T[]): T[] {
  const year = rows.map((r) => r.academic_year).sort().at(-1);
  return rows.filter((r) => r.academic_year === year);
}

export default function FormationDetailView({ id }: { id: string }) {
  const [f, setF] = useState<FormationDetail | null>(null);
  const [fees, setFees] = useState<Fee[]>([]);
  const [conditions, setConditions] = useState<AdmissionCondition[]>([]);
  const [state, setState] = useState<"loading" | "ok" | "error">("loading");

  useEffect(() => {
    Promise.all([fetchFormation(id), fetchFees(id).catch(() => []), fetchConditions(id).catch(() => [])])
      .then(([formation, fe, co]) => {
        setF(formation);
        setFees(latest(fe));
        setConditions(latest(co));
        setState("ok");
        document.title = `${clean(formation.title)} · IIT`;
      })
      .catch(() => setState("error"));
  }, [id]);

  if (state === "loading") {
    return (
      <section className="section">
        <div className="container"><div className="card skeleton tall" aria-label="Chargement" /></div>
      </section>
    );
  }

  if (state === "error" || !f) {
    return (
      <section className="section">
        <div className="container">
          <p className="notice">Cette formation est introuvable.</p>
          <Link className="link-arrow" href="/formations">← Retour aux formations</Link>
        </div>
      </section>
    );
  }

  const title = clean(f.title);
  const year = fees[0]?.academic_year ?? conditions[0]?.academic_year;
  const askHref = `/chat?q=${encodeURIComponent(`J'aimerais en savoir plus sur la formation « ${title} ».`)}`;

  return (
    <>
      <section className="page-hero">
        <div className="container">
          <Link className="breadcrumb" href="/formations">← Formations</Link>
          <span className="badge badge-light">{f.program_type.label}</span>
          <h1>{title}</h1>
          <p>{clean(f.summary)}</p>
          <dl className="facts">
            <div><dt>Durée</dt><dd>{duration(f)}</dd></div>
            {f.study_mode && <div><dt>Mode</dt><dd>{STUDY_MODES[f.study_mode] ?? f.study_mode}</dd></div>}
            {f.teaching_language && <div><dt>Langue</dt><dd>{LANGUAGES[f.teaching_language] ?? f.teaching_language}</dd></div>}
            {f.diploma_awarded && <div><dt>Diplôme</dt><dd>{clean(f.diploma_awarded).replace(/\s*\(intitulé à confirmer\)/i, "")}</dd></div>}
          </dl>
        </div>
      </section>

      <section className="section">
        <div className="container detail-layout">
          <div className="detail-main">
            {f.description && (
              <article className="panel">
                <h2>Programme</h2>
                <p>{clean(f.description)}</p>
              </article>
            )}

            {(conditions.length > 0 || f.prerequisites.length > 0) && (
              <article className="panel">
                <h2>Admission {year && <small>{year}</small>}</h2>
                <ul className="list">
                  {f.prerequisites.map((p) => (
                    <li key={`p${p.id}`}>
                      <b>{clean(p.label)}</b>
                      {p.description && <span>{clean(p.description)}</span>}
                    </li>
                  ))}
                  {conditions.map((c) => (
                    <li key={`c${c.id}`}>
                      <b>{CONDITION_KINDS[c.kind] ?? c.kind}</b>
                      {c.description && <span>{clean(c.description)}</span>}
                      {c.minimum_average && <span>Moyenne minimale : {Number(c.minimum_average).toString().replace(".", ",")}/20</span>}
                      {c.eligible_bac_sections && <span>Bac : {c.eligible_bac_sections.join(", ")}</span>}
                    </li>
                  ))}
                </ul>
              </article>
            )}

            {f.career_outcomes.length > 0 && (
              <article className="panel">
                <h2>Débouchés</h2>
                <div className="tags">
                  {f.career_outcomes.map((o) => <span key={o.id} className="tag">{clean(o.title)}</span>)}
                </div>
              </article>
            )}

            {f.pathways.length > 0 && (
              <article className="panel">
                <h2>Poursuite d&apos;études</h2>
                <ul className="list">
                  {f.pathways.map((p) => (
                    <li key={p.id}>
                      <Link href={`/formations/${p.to_formation.id}`}><b>{clean(p.to_formation.title)} →</b></Link>
                      {p.entry_level && <span>{clean(p.entry_level)}</span>}
                      {p.conditions && <span>{clean(p.conditions)}</span>}
                    </li>
                  ))}
                </ul>
              </article>
            )}
          </div>

          <aside className="detail-side">
            {fees.length > 0 && (
              <div className="panel fees">
                <h2>Frais {year && <small>{year}</small>}</h2>
                {fees.map((fee) => (
                  <div key={fee.id} className="fee">
                    <span>{FEE_TYPES[fee.fee_type] ?? fee.fee_type}</span>
                    <b>{money(fee.amount, fee.currency)}</b>
                    {fee.payment_terms && <small>{clean(fee.payment_terms)}</small>}
                  </div>
                ))}
              </div>
            )}
            <div className="panel panel-accent">
              <h2>Une question ?</h2>
              <p>L&apos;assistant d&apos;orientation te répond sur cette formation.</p>
              <Link className="btn btn-light" href={askHref}>Demander à l&apos;assistant</Link>
            </div>
          </aside>
        </div>
      </section>
    </>
  );
}
