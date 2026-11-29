import { Component, OnDestroy, OnInit, signal } from '@angular/core';
import { RouterLink } from '@angular/router';
import { Subscription, combineLatest, catchError, forkJoin, map, of, switchMap } from 'rxjs';
import { HttpClient } from '@angular/common/http';
import { CatalogService } from '../../services/catalog.service';
import { FavoritesService } from '../../services/favorites.service';
import { TitleCardComponent } from '../../components/title-card/title-card';
import { Title } from '../../models/title';

/**
 * Избранное пользователя (лайки). ПР3: GET /api/favorites вернёт список,
 * сейчас — залайканные id из localStorage, сопоставленные с каталогом.
 */
@Component({
  selector: 'app-favorites',
  imports: [RouterLink, TitleCardComponent],
  templateUrl: './favorites.html',
})
export class FavoritesComponent implements OnInit, OnDestroy {
  protected readonly items = signal<Title[]>([]);
  protected readonly loading = signal(true);

  private readonly subs = new Subscription();

  constructor(
    private catalog: CatalogService,
    private favorites: FavoritesService,
    private http: HttpClient,
  ) {}

  ngOnInit(): void {
    this.subs.add(
      combineLatest([this.catalog.titles, this.favorites.ids])
        .pipe(
          switchMap(([titles, ids]) => {
            const byId = new Map(titles.map((t) => [t.id, t]));
            const local = ids.map((id) => byId.get(id)).filter((t): t is Title => !!t);
            const externalIds = ids.filter((id) => !byId.has(id));
            if (!externalIds.length) return of(local);
            return forkJoin(externalIds.map((id) =>
              this.http.get<Title>(`/api/titles/${encodeURIComponent(id)}`).pipe(catchError(() => of(null))),
            )).pipe(map((external) => [...local, ...external.filter((t): t is Title => t !== null)]));
          }),
        )
        .subscribe((items) => {
          this.items.set(items);
          this.loading.set(false);
        }),
    );
  }

  ngOnDestroy(): void {
    this.subs.unsubscribe();
  }
}
