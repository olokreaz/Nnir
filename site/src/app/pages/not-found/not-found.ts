import { Component, RESPONSE_INIT, inject } from '@angular/core';
import { RouterLink } from '@angular/router';

@Component({
  selector: 'app-not-found',
  imports: [RouterLink],
  templateUrl: './not-found.html',
})
export class NotFoundComponent {
  constructor() {
    // Серверный рендер отвечает честным 404, а не 200 с текстом «не найдено».
    // Гостю, которому закрыта админка, guard показывает этот же экран.
    const response = inject(RESPONSE_INIT, { optional: true });
    if (response) response.status = 404;
  }
}
