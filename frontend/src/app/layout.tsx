import type { Metadata } from "next";
import type { ReactNode } from "react";

import { Providers } from "@/components/Providers";
import "./globals.css";

export const metadata: Metadata = {
  title: "VeriClaim — Multimodal Claim Verification & Fraud Audit",
  description:
    "Explainable multimodal claims verification, Hybrid Policy RAG, Neo4j Fraud Graph, and Human-in-the-Loop Adjuster Workbench.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en">
      <body>
        <Providers>{children}</Providers>
      </body>
    </html>
  );
}
