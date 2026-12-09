import type { Metadata } from "next";
import FormationsGrid from "../../components/FormationsGrid";

export const metadata: Metadata = { title: "Formations" };

export default function FormationsPage() {
  return (
    <>
      <section className="page-hero">
        <div className="container">
          <span className="hero-kicker">Catalogue 2026 – 2027</span>
          <h1>Nos formations</h1>
          <p>Licences, cycle préparatoire et cycle ingénieur : choisis le parcours qui correspond à ton projet.</p>
        </div>
      </section>
      <section className="section">
        <div className="container">
          <FormationsGrid filters />
        </div>
      </section>
    </>
  );
}
