// Accès à l'API FastAPI (catalogue public). Les pages n'affichent que les formations de l'IIT.

export const API_URL = process.env.NEXT_PUBLIC_API_BASE_URL || "http://127.0.0.1:8000";
export const INSTITUTION = "IIT";

export type ProgramType = { id: number; code: string; label: string };

export type FormationSummary = {
  id: number;
  code: string;
  title: string;
  summary: string | null;
  program_type: ProgramType;
  duration_semesters: number | null;
  duration_years: number | null;
  study_mode: string | null;
};

export type FormationDetail = FormationSummary & {
  description: string | null;
  teaching_language: string | null;
  diploma_awarded: string | null;
  prerequisites: { id: number; label: string; description: string | null; is_mandatory: boolean }[];
  career_outcomes: { id: number; title: string; sector: string | null; description: string | null }[];
  pathways: { id: number; to_formation: { id: number; title: string }; entry_level: string | null; conditions: string | null }[];
};

export type Fee = { id: number; academic_year: string; fee_type: string; amount: string; currency: string; payment_terms: string | null };

export type AdmissionCondition = {
  id: number;
  academic_year: string;
  kind: string;
  description: string | null;
  minimum_average: string | null;
  eligible_bac_sections: string[] | null;
};

async function getJson<T>(path: string): Promise<T> {
  const res = await fetch(`${API_URL}/api/v1${path}`, { cache: "no-store" });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json() as Promise<T>;
}

export const fetchFormations = () =>
  getJson<{ items: FormationSummary[] }>(`/formations?etablissement=${INSTITUTION}&taille=50`).then((d) => d.items);
export const fetchFormation = (id: string) => getJson<FormationDetail>(`/formations/${id}`);
export const fetchFees = (id: string) => getJson<{ items: Fee[] }>(`/formations/${id}/tarifs`).then((d) => d.items);
export const fetchConditions = (id: string) =>
  getJson<{ conditions: AdmissionCondition[] }>(`/formations/${id}/conditions-admission`).then((d) => d.conditions);

/** Retire les marqueurs techniques des données de démonstration : « (DEMO) », « (FICTIF) ». */
export function clean(text: string | null | undefined): string {
  const t = (text ?? "").replace(/\s*\((DEMO|FICTIF)\)/gi, "").replace(/^Contenu FICTIF\s*:\s*/i, "").trim();
  return t.charAt(0).toUpperCase() + t.slice(1);
}

export function duration(f: Pick<FormationSummary, "duration_years" | "duration_semesters">): string {
  if (f.duration_years) return `${f.duration_years % 1 === 0 ? f.duration_years.toFixed(0) : f.duration_years} an${f.duration_years > 1 ? "s" : ""}`;
  if (f.duration_semesters) return `${f.duration_semesters} semestres`;
  return "—";
}

export const STUDY_MODES: Record<string, string> = { on_site: "Présentiel", online: "En ligne", hybrid: "Hybride" };
export const FEE_TYPES: Record<string, string> = { registration: "Frais d'inscription", tuition: "Frais de scolarité" };
export const CONDITION_KINDS: Record<string, string> = {
  dossier_review: "Étude du dossier",
  qcm: "Test QCM",
  interview: "Entretien",
};
export const LANGUAGES: Record<string, string> = { fr: "Français", en: "Anglais", ar: "Arabe" };

export function money(amount: string, currency: string): string {
  const n = Number(amount);
  return `${Number.isFinite(n) ? n.toLocaleString("fr-FR", { maximumFractionDigits: 3 }) : amount} ${currency === "TND" ? "DT" : currency}`;
}
