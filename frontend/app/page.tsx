import Link from "next/link";
import QuickAsk from "../components/QuickAsk";
import FormationsGrid from "../components/FormationsGrid";

const STEPS = [
  {
    title: "Pose ta question",
    text: "Écris comme tu parles : en français, en tunisien ou en Arabizi. Frais, conditions d'admission, débouchés…",
  },
  {
    title: "Reçois un conseil adapté",
    text: "L'assistant tient compte de ton bac, de ta moyenne et de tes centres d'intérêt pour te proposer les bons parcours.",
  },
  {
    title: "Choisis ta formation",
    text: "Consulte le détail de chaque formation : programme, frais, conditions d'admission et passerelles.",
  },
];

export default function Home() {
  return (
    <>
      <section className="hero">
        <div className="container hero-inner">
          <div className="hero-copy">
            <span className="hero-kicker">Orientation 2026 – 2027</span>
            <h1>
              Construis ton avenir
              <br />à <span className="accent">l&apos;IIT</span>.
            </h1>
            <p>
              Découvre nos formations en informatique et en ingénierie, et obtiens des réponses claires à toutes tes
              questions grâce à notre assistant d&apos;orientation.
            </p>
            <div className="hero-actions">
              <Link className="btn btn-primary" href="/formations">Voir les formations</Link>
              <Link className="btn btn-ghost-light" href="/chat">Parler à l&apos;assistant</Link>
            </div>
          </div>
          <QuickAsk />
        </div>
      </section>

      <section className="section">
        <div className="container">
          <div className="section-head">
            <div>
              <span className="kicker">Nos formations</span>
              <h2>Trouve le parcours qui te correspond</h2>
            </div>
            <Link className="link-arrow" href="/formations">Toutes les formations →</Link>
          </div>
          <FormationsGrid limit={3} />
        </div>
      </section>

      <section className="section section-soft">
        <div className="container">
          <div className="section-head center">
            <div>
              <span className="kicker">L&apos;assistant d&apos;orientation</span>
              <h2>Des réponses en quelques secondes</h2>
            </div>
          </div>
          <ol className="steps">
            {STEPS.map((s, i) => (
              <li key={s.title} className="step">
                <span className="step-num">{i + 1}</span>
                <h3>{s.title}</h3>
                <p>{s.text}</p>
              </li>
            ))}
          </ol>
        </div>
      </section>

      <section className="cta-band">
        <div className="container cta-inner">
          <div>
            <h2>Tu hésites encore ?</h2>
            <p>L&apos;assistant t&apos;aide à comparer les formations selon ton profil.</p>
          </div>
          <Link className="btn btn-light" href="/chat">Commencer la discussion</Link>
        </div>
      </section>
    </>
  );
}
