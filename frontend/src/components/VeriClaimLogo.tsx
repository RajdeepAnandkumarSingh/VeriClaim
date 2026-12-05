"use client";

import { useId } from "react";

interface VeriClaimLogoProps {
  size?: number;
  showWordmark?: boolean;
  subtitle?: string;
}

export function VeriClaimLogo({
  size = 32,
  showWordmark = true,
  subtitle,
}: VeriClaimLogoProps) {
  const gradId = useId();
  const accentId = useId();

  return (
    <div className="brand">
      <svg
        width={size}
        height={size}
        viewBox="0 0 32 32"
        fill="none"
        xmlns="http://www.w3.org/2000/svg"
        className="brand-svg"
        aria-hidden="true"
      >
        <defs>
          <linearGradient
            id={gradId}
            x1="2"
            y1="2"
            x2="30"
            y2="30"
            gradientUnits="userSpaceOnUse"
          >
            <stop offset="0%" stopColor="#635bff" />
            <stop offset="68%" stopColor="#8b5cf6" />
            <stop offset="100%" stopColor="#ff3d9a" stopOpacity="0.92" />
          </linearGradient>
          <linearGradient
            id={accentId}
            x1="22"
            y1="3"
            x2="29"
            y2="12"
            gradientUnits="userSpaceOnUse"
          >
            <stop offset="0%" stopColor="#ff3d9a" stopOpacity="0.45" />
            <stop offset="100%" stopColor="#ffffff" stopOpacity="0" />
          </linearGradient>
        </defs>

        {/* Rounded geometric shield container */}
        <path
          d="M16 2.25C16 2.25 7.25 4.45 4.5 5.4C3.9 5.61 3.5 6.18 3.5 6.82V15.1C3.5 22.15 8.65 27.3 15.25 29.62C15.73 29.79 16.27 29.79 16.75 29.62C23.35 27.3 28.5 22.15 28.5 15.1V6.82C28.5 6.18 28.1 5.61 27.5 5.4C24.75 4.45 16 2.25 16 2.25Z"
          fill={`url(#${gradId})`}
        />
        <path
          d="M16 2.25C16 2.25 24.75 4.45 27.5 5.4C28.1 5.61 28.5 6.18 28.5 6.82V13.5C24.2 10.2 19.6 6.2 16 2.25Z"
          fill={`url(#${accentId})`}
        />

        {/* Precision white V-checkmark */}
        <path
          d="M10.25 15.5L14.5 20.25L22.25 11.25"
          stroke="#ffffff"
          strokeWidth="2.5"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </svg>

      {showWordmark && (
        <div>
          <span className="brand-wordmark">VeriClaim</span>
          {subtitle && <p className="brand-subtitle">{subtitle}</p>}
        </div>
      )}
    </div>
  );
}
