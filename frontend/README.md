# Frontend — IIT (Institut International de Technologie)

Next.js, React, TypeScript, CSS. Charte graphique IIT : rouge `#ca3120` et bleu marine `#020d6e`.

## Pages

| Route | Contenu |
|---|---|
| `/` | Accueil : présentation, question rapide à l'assistant, aperçu des formations |
| `/formations` | Catalogue des formations de l'IIT (filtre par type, recherche) — `GET /api/v1/formations?etablissement=IIT` |
| `/formations/[id]` | Fiche formation : programme, admission, frais, débouchés, poursuite d'études |
| `/chat` | Assistant d'orientation (LLM) avec mémoire du profil ; `/chat?q=…` envoie directement une question |

## Lancer

```powershell
npm install
npm run dev
```

Ouvrir http://localhost:3000. Le Backend doit tourner sur http://127.0.0.1:8000 (sinon copier `.env.example`
vers `.env.local` et modifier `NEXT_PUBLIC_API_BASE_URL`).
