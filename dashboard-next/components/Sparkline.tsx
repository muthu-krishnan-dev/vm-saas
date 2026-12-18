'use client';

import { useId } from 'react';

export interface MetricPoint {
  t?: string | null;
  v: number;
}

interface SparklineProps {
  title: string;
  points?: MetricPoint[];
  maxPoints?: number;
  color?: 'accent' | 'warn' | 'danger';
  suffix?: string;
  fixedMax?: number;
}

export default function Sparkline({
  title,
  points = [],
  maxPoints = 100,
  color = 'accent',
  suffix = '',
  fixedMax,
}: SparklineProps) {
  const id = useId().replace(/:/g, '');
  const values = points.slice(-maxPoints).map(point => Number(point.v)).filter(Number.isFinite);
  if (!values.length) {
    return (
      <div className="sparkline-empty">
        <div className="muted">{title}</div>
        <div className="empty-state">No stored samples</div>
      </div>
    );
  }

  const max = fixedMax ?? Math.max(...values, 1);
  const min = fixedMax ? 0 : Math.min(0, ...values);
  const range = Math.max(max - min, 1);
  const coords = values.map((value, index) => ({
    x: values.length === 1 ? 160 : (index / (values.length - 1)) * 320,
    y: 58 - ((value - min) / range) * 52,
  }));
  const line = coords.map((point, index) => `${index === 0 ? 'M' : 'L'}${point.x.toFixed(2)},${point.y.toFixed(2)}`).join(' ');
  const area = `${line} L320,60 L0,60 Z`;
  const latest = values[values.length - 1];

  return (
    <div className="sparkline">
      <div className="sparkline-head">
        <span className="muted">{title}</span>
        <strong>{formatValue(latest)}{suffix}</strong>
      </div>
      <svg viewBox="0 0 320 60" preserveAspectRatio="none" role="img" aria-label={`${title} trend`}>
        <defs>
          <linearGradient id={`spark-${id}`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={`var(--${color})`} stopOpacity="0.3" />
            <stop offset="100%" stopColor={`var(--${color})`} stopOpacity="0" />
          </linearGradient>
        </defs>
        <path d={area} fill={`url(#spark-${id})`} stroke="none" />
        <path d={line} fill="none" stroke={`var(--${color})`} strokeWidth="2" vectorEffect="non-scaling-stroke" />
      </svg>
      <div className="sparkline-foot">
        <span>{values.length} samples</span>
        <span>max {formatValue(max)}{suffix}</span>
      </div>
    </div>
  );
}

function formatValue(value: number): string {
  return Number.isInteger(value) ? String(value) : value.toFixed(1);
}
