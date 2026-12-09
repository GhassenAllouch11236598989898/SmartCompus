import type { Metadata } from "next";
import ChatPanel from "../../components/ChatPanel";

export const metadata: Metadata = {
  title: "Assistant d'orientation",
  description: "Pose tes questions sur les formations de l'IIT, en français, en tunisien ou en Arabizi.",
};

export default function ChatPage() {
  return (
    <section className="chat-page">
      <div className="container">
        <ChatPanel />
      </div>
    </section>
  );
}
