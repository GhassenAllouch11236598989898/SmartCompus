"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState } from "react";

const LINKS = [
  { href: "/", label: "Accueil" },
  { href: "/formations", label: "Formations" },
  { href: "/chat", label: "Assistant" },
];

export function Logo() {
  return (
    <Link className="logo" href="/" aria-label="Institut International de Technologie — accueil">
      <span className="logo-mark" aria-hidden="true">IIT</span>
      <span className="logo-text">
        <b>Institut International</b>
        <span>de Technologie</span>
      </span>
    </Link>
  );
}

export default function SiteHeader() {
  const pathname = usePathname();
  const [open, setOpen] = useState(false);
  const isActive = (href: string) => (href === "/" ? pathname === "/" : pathname.startsWith(href));

  return (
    <header className="header">
      <div className="container header-inner">
        <Logo />
        <button
          className="menu-toggle"
          type="button"
          aria-expanded={open}
          aria-controls="main-nav"
          aria-label="Menu"
          onClick={() => setOpen((o) => !o)}
        >
          <span /><span /><span />
        </button>
        <nav id="main-nav" className={`nav ${open ? "open" : ""}`} aria-label="Navigation principale">
          {LINKS.map((l) => (
            <Link key={l.href} href={l.href} className={isActive(l.href) ? "active" : undefined} onClick={() => setOpen(false)}>
              {l.label}
            </Link>
          ))}
          <Link href="/chat" className="btn btn-primary btn-sm nav-cta" onClick={() => setOpen(false)}>
            Poser une question
          </Link>
        </nav>
      </div>
    </header>
  );
}
