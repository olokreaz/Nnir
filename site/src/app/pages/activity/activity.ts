import { Component, OnDestroy, OnInit, inject, signal } from '@angular/core';
import { RouterLink } from '@angular/router';
import { DatePipe } from '@angular/common';
import { Subscription, combineLatest } from 'rxjs';
import { ActivityService, ActivityEvent } from '../../services/activity.service';
import { OrdersService, Order } from '../../services/orders.service';

/** Группа событий за один день — чтобы лента читалась, а не сливалась. */
interface DayGroup {
  key: string;
  label: string;
  events: (ActivityEvent & { order?: Order })[];
}

/**
 * «Недавние» (/activity): только лента действий — что посмотрели, заказали,
 * добавили в избранное, скачали magnet. Загрузки со статусами живут отдельно
 * на /downloads, чтобы страница не была свалкой из двух разных списков.
 */
@Component({
  selector: 'app-activity',
  imports: [RouterLink, DatePipe],
  templateUrl: './activity.html',
})
export class ActivityComponent implements OnInit, OnDestroy {
  protected readonly groups = signal<DayGroup[]>([]);
  protected readonly loading = signal(true);

  private readonly activitySvc = inject(ActivityService);
  private readonly ordersSvc = inject(OrdersService);
  private readonly subs = new Subscription();

  ngOnInit(): void {
    this.activitySvc.load();
    this.subs.add(
      combineLatest([this.activitySvc.events, this.ordersSvc.list()]).subscribe(([events, orders]) => {
        this.loading.set(false);
        const ready = new Map<string, Order>();
        for (const o of orders) {
          if (o.status === 'ready' && !ready.has(o.titleId)) ready.set(o.titleId, o);
        }
        this.groups.set(groupByDay(events.map((ev) => ({ ...ev, order: ready.get(ev.titleId) }))));
      }),
    );
  }

  ngOnDestroy(): void {
    this.subs.unsubscribe();
  }

  meta(ev: ActivityEvent): { icon: string; label: string } {
    switch (ev.type) {
      case 'watch': return { icon: '▶', label: 'Смотрел' };
      case 'order': return { icon: '⬇️', label: 'Заказал' };
      case 'favorite': return { icon: '❤️', label: 'В избранное' };
      case 'magnet': return { icon: '🧲', label: 'Скачал magnet' };
      default: return { icon: '•', label: ev.type };
    }
  }

  fmtTime(iso: string): string {
    const d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    return d.toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' });
  }
}

/** Сегодня / Вчера / «12 декабря» — по локальной дате события. */
function groupByDay(events: (ActivityEvent & { order?: Order })[]): DayGroup[] {
  const today = startOfDay(new Date());
  const groups = new Map<string, DayGroup>();
  for (const ev of events) {
    const d = new Date(ev.createdAt);
    const key = isNaN(d.getTime()) ? 'unknown' : startOfDay(d).toISOString().slice(0, 10);
    let g = groups.get(key);
    if (!g) {
      g = { key, label: dayLabel(d), events: [] };
      groups.set(key, g);
    }
    g.events.push(ev);
  }
  return [...groups.values()].sort((a, b) => (a.key < b.key ? 1 : -1));
}

function startOfDay(d: Date): Date {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate());
}

function dayLabel(d: Date): string {
  if (isNaN(d.getTime())) return 'Ранее';
  const day = startOfDay(d).getTime();
  const today = startOfDay(new Date()).getTime();
  if (day === today) return 'Сегодня';
  if (day === today - 86400_000) return 'Вчера';
  return d.toLocaleDateString('ru-RU', { day: 'numeric', month: 'long' });
}
