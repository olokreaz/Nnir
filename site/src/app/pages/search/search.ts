import { Component, OnDestroy, OnInit, signal } from '@angular/core';
import { ActivatedRoute, RouterLink } from '@angular/router';
import { Subscription } from 'rxjs';
import { CatalogService } from '../../services/catalog.service';
import { TitleCardComponent } from '../../components/title-card/title-card';
import { Title } from '../../models/title';

/**
 * Страница результатов поиска. ЕДИНСТВЕННОЕ место ввода — строка в шапке:
 * Enter → /search?q=... → сюда приходит ?q, этот компонент выполняет поиск
 * (морфология, опечатки, OMDB/Shikimori) и показывает результат + лоадер.
 */
@Component({
  selector: 'app-search',
  imports: [RouterLink, TitleCardComponent],
  templateUrl: './search.html',
})
export class SearchComponent implements OnInit, OnDestroy {
  protected readonly query = signal('');
  protected readonly results = signal<Title[]>([]);
  protected readonly searching = signal(true);

  private readonly subs = new Subscription();

  constructor(
    private route: ActivatedRoute,
    private catalog: CatalogService,
  ) {}

  ngOnInit(): void {
    // Запрос берём из URL (ставит шапка через Enter). Глубокая ссылка тоже работает.
    this.subs.add(
      this.route.queryParamMap.subscribe((params) => {
        const q = params.get('q') ?? '';
        this.query.set(q);
        this.run(q);
      }),
    );
  }

  private run(q: string): void {
    this.searching.set(true);
    this.subs.add(
      this.catalog.search(q).subscribe({
        next: (results) => {
          // Гонка: внешние источники (OMDB/Shikimori) медленные — если за время
          // запроса пользователь ввёл новый запрос, старый ответ не показываем.
          if (q !== this.query()) return;
          this.results.set(results);
          this.searching.set(false);
        },
        error: () => {
          if (q !== this.query()) return;
          this.searching.set(false);
        },
      }),
    );
  }

  ngOnDestroy(): void {
    this.subs.unsubscribe();
  }
}