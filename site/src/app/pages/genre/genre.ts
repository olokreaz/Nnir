import { Component, OnDestroy, OnInit, inject, signal } from '@angular/core';
import { ActivatedRoute, RouterLink } from '@angular/router';
import { Subscription } from 'rxjs';
import { CatalogService } from '../../services/catalog.service';
import { TitleCardComponent } from '../../components/title-card/title-card';
import { SORT_LABELS, SortKey, Title } from '../../models/title';

/**
 * Страница жанра («Смотреть все» из ленты на главной): все тайтлы жанра из БД
 * с сортировкой. Данные — GET /api/genres/{genre}?sort=...
 */
@Component({
  selector: 'app-genre',
  imports: [RouterLink, TitleCardComponent],
  templateUrl: './genre.html',
})
export class GenreComponent implements OnInit, OnDestroy {
  protected readonly items = signal<Title[]>([]);
  protected readonly label = signal('');
  protected readonly sort = signal<SortKey>('popular');
  protected readonly loading = signal(true);
  protected readonly sortKeys = Object.keys(SORT_LABELS) as SortKey[];
  protected readonly sortLabels = SORT_LABELS;

  private readonly subs = new Subscription();
  private genre = '';

  private readonly route = inject(ActivatedRoute);
  private readonly catalog = inject(CatalogService);

  ngOnInit(): void {
    const raw = this.route.snapshot.paramMap.get('id');
    this.genre = (raw ?? '').trim();
    if (!this.genre) {
      this.loading.set(false);
      return;
    }
    this.label.set(this.genre.charAt(0).toUpperCase() + this.genre.slice(1));
    this.load();
  }

  setSort(key: SortKey): void {
    if (key === this.sort()) return;
    this.sort.set(key);
    this.load();
  }

  ngOnDestroy(): void {
    this.subs.unsubscribe();
  }

  private load(): void {
    this.loading.set(true);
    this.subs.add(
      this.catalog.getByGenre(this.genre, this.sort()).subscribe({
        next: (items) => {
          this.items.set(items);
          this.loading.set(false);
        },
        error: () => {
          this.items.set([]);
          this.loading.set(false);
        },
      }),
    );
  }
}
