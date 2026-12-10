import type { Metadata } from "next";
import Link from "next/link";
import SiteHeader from "../components/SiteHeader";
import "./globals.css";

export const metadata: Metadata = {
  title: { default: "IIT — Orientation et formations", template: "%s · IIT" },
  description:
    "Découvrez les formations de l'Institut International de Technologie et posez vos questions à l'assistant d'orientation, en français, en tunisien ou en Arabizi.",
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="fr">
      <head>
        <link rel="preconnect" href="https://fonts.googleapis.com" />
        <link rel="preconnect" href="https://fonts.gstatic.com" crossOrigin="" />
        {/* eslint-disable-next-line @next/next/no-page-custom-font */}
        <link
          rel="stylesheet"
          href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap"
        />
      </head>
      <body>
        <SiteHeader />
        <main>{children}</main>
        <footer className="footer">
          <div className="container footer-inner">
            <div>
              <div className="footer-brand">
                <span className="logo-mark" aria-hidden="true">IIT</span>
                <b>Institut International de Technologie</b>
              </div>
              <p>Établissement privé d&apos;enseignement supérieur.</p>
            </div>
            <nav aria-label="Liens du pied de page">
              <Link href="/formations">Formations</Link>
              <Link href="/chat">Assistant d&apos;orientation</Link>
            </nav>
          </div>
          <div className="container footer-bottom">© {new Date().getFullYear()} Institut International de Technologie</div>
        </footer>
      </body>
    </html>
  );
}
