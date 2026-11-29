import type { Metadata } from "next";
import type { ReactNode } from "react";

import "./globals.css";

export const metadata: Metadata = {
  title: "VeriClaim — Multimodal Claim Verification & Fraud Audit",
  description:
    "Explainable multimodal claims verification, Hybrid Policy RAG, Neo4j Fraud Graph, and Human-in-the-Loop Adjuster Workbench.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
