import { TestBed } from '@angular/core/testing';
import { ConfirmationService } from 'primeng/api';
import { GraphApiService, GraphResponse } from '../../api/graph-api.service';
import { ViewGraphsDialog } from './view-graphs';

describe('ViewGraphsDialog', () => {
  it('shows the first graph as soon as creation completes without another click', async () => {
    const graph: GraphResponse = {
      graph_id: 1,
      name: 'New Graph',
      architecture: 'hierfl',
      metadata: null,
    };
    const api = { listGraphs: async () => [], createGraph: async () => graph };
    TestBed.configureTestingModule({
      providers: [ConfirmationService, { provide: GraphApiService, useValue: api }],
    });
    const fixture = TestBed.createComponent(ViewGraphsDialog);
    const dialog: HTMLElement = fixture.nativeElement;
    await fixture.whenStable();
    expect(dialog.querySelector('.empty-state')).not.toBeNull();

    await fixture.componentInstance.createEmptyGraph();
    await fixture.whenStable();

    expect(dialog.querySelector('.empty-state')).toBeNull();
    expect(dialog.querySelector<HTMLInputElement>('.graph-item__name-edit')?.value).toBe(graph.name);
  });
});
