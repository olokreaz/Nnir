import { Component, OnInit, computed, inject, signal } from '@angular/core';
import { RouterLink } from '@angular/router';
import { AdminService, AdminStats, StatsPoint } from '../../services/admin.service';

type Range = '24h' | '7d' | '30d';

/** Геометрия мини-графика: одна шкала на серию, без осей — читаются тренды. */
const CHART_W = 300;
const CHART_H = 80;
const PAD = 4;

/** Ломаная по значениям; пустой ряд — пустая строка (шаблон покажет «нет данных»). */
function linePath(values: number[]): string {
  if (values.length < 2) return '';
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  return values
    .map((v, i) => {
      const x = PAD + (i / (values.length - 1)) * (CHART_W - PAD * 2);
      const y = CHART_H - PAD - ((v - min) / span) * (CHART_H - PAD * 2);
      return `${i ? 'L' : 'M'}${x.toFixed(1)} ${y.toFixed(1)}`;
    })
    .join(' ');
}

/** Та же ломаная, но с заливкой до низа — для объёма. */
function areaPath(values: number[]): string {
  const line = linePath(values);
  if (!line) return '';
  const base = CHART_H - PAD;
  return `${line} L${CHART_W - PAD} ${base} L${PAD} ${base} Z`;
}

/**
 * Дашборд админки (/admin): сводка и динамика.
 *
 * История приходит из nnir_core.stats_snapshots (срез раз в 15 минут), поэтому
 * графики не дёргают COUNT(*) на каждый чих. Кнопки под графиками отдают тот же
 * срез модели: markdown — вставить в чат, JSON — скачать и скормить скрипту.
 */
@Component({
  selector: 'app-admin',
  imports: [RouterLink],
  templateUrl: './admin.html',
})
export class AdminComponent implements OnInit {
  protected readonly stats = signal<AdminStats | null>(null);
  protected readonly loading = signal(true);
  protected readonly error = signal('');

  protected readonly range = signal<Range>('24h');
  protected readonly ranges: { id: Range; label: string }[] = [
    { id: '24h', label: '24 ч' },
    { id: '7d', label: '7 дн' },
    { id: '30d', label: '30 дн' },
  ];
  protected readonly points = signal<StatsPoint[]>([]);
  protected readonly seriesLoading = signal(false);
  protected readonly note = signal('');

  private readonly admin = inject(AdminService);
  private noteTimer: ReturnType<typeof setTimeout> | null = null;

  ngOnInit(): void {
    this.load();
    this.loadSeries();
  }

  load(): void {
    this.loading.set(true);
    this.admin.stats().subscribe((s) => {
      this.loading.set(false);
      if (!s) {
        this.error.set('Не удалось собрать статистику (нужны права админа).');
        return;
      }
      this.error.set('');
      this.stats.set(s);
    });
  }

  loadSeries(): void {
    this.seriesLoading.set(true);
    this.admin.history(this.range()).subscribe((h) => {
      this.seriesLoading.set(false);
      this.points.set(h?.points ?? []);
    });
  }

  setRange(r: Range): void {
    if (this.range() === r) return;
    this.range.set(r);
    this.loadSeries();
  }

  refresh(): void {
    this.load();
    this.loadSeries();
  }

  takeSnapshot(): void {
    this.seriesLoading.set(true);
    this.admin.snapshot().subscribe((p) => {
      this.seriesLoading.set(false);
      this.say(p ? 'Срез снят.' : 'Срез не записался — смотри логи «мозга».');
      this.loadSeries();
      if (p) this.load();
    });
  }

  /** Markdown-срез в буфер: вставил в чат модели — она видит тренды таблицами. */
  copyForModel(): void {
    this.admin.exportMarkdown(this.range()).subscribe({
      next: (text) => {
        if (!navigator.clipboard) {
          this.say('Браузер не дал доступ к буферу — скачайте JSON.');
          return;
        }
        navigator.clipboard.writeText(text).then(
          () => this.say('Срез скопирован — вставляйте в чат модели.'),
          () => this.say('Браузер не дал доступ к буферу — скачайте JSON.'),
        );
      },
      error: () => this.say('Не удалось собрать выгрузку.'),
    });
  }

  /** JSON-файл: тот же срез для скрипта или ноутбука. */
  downloadJson(): void {
    this.admin.exportJson(this.range()).subscribe({
      next: (text) => {
        const blob = new Blob([text], { type: 'application/json' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `nnir-stats-${this.range()}.json`;
        a.click();
        URL.revokeObjectURL(url);
        this.say('JSON скачан.');
      },
      error: () => this.say('Не удалось собрать выгрузку.'),
    });
  }

  bytes(n: number): string {
    if (!n) return '0 Б';
    const u = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ'];
    let i = 0, v = n;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    return `${v.toFixed(1)} ${u[i]}`;
  }

  /** Подпись точки на графике: локальное время, без секунд. */
  when(iso: string): string {
    const d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    return d.toLocaleString('ru-RU', {
      day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit',
    });
  }

  protected readonly last = computed(() => this.points()[this.points().length - 1] ?? null);

  /** Подпись периода для карточек: «24 ч», а не «24h». */
  protected readonly rangeLabel = computed(
    () => this.ranges.find((r) => r.id === this.range())?.label ?? this.range(),
  );

  /** «1 точка / 2 точки / 5 точек» — без «24 точек». */
  protected pointsWord(n: number): string {
    const mod10 = n % 10;
    const mod100 = n % 100;
    if (mod10 === 1 && mod100 !== 11) return 'точка';
    if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return 'точки';
    return 'точек';
  }

  /** Готовые пути для SVG: пересчитываются при смене диапазона. */
  protected readonly lines = computed(() => {
    const p = this.points();
    return {
      ready: linePath(p.map((x) => x.ready)),
      active: linePath(p.map((x) => x.active)),
      pending: linePath(p.map((x) => x.pending)),
      errors: linePath(p.map((x) => x.errors)),
      users: linePath(p.map((x) => x.users)),
      titles: linePath(p.map((x) => x.titles)),
      bytes: areaPath(p.map((x) => x.bytes)),
      bytesLine: linePath(p.map((x) => x.bytes)),
      jobs: linePath(p.map((x) => x.jobsQueued + x.jobsRunning)),
    };
  });

  private say(text: string): void {
    this.note.set(text);
    if (this.noteTimer) clearTimeout(this.noteTimer);
    this.noteTimer = setTimeout(() => this.note.set(''), 4000);
  }
}
