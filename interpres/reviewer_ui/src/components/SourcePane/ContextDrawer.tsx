import type { SourceView } from '../../app/types';
import { stringify } from '../../lib/formatting';

interface Props {
  source: SourceView;
}

export const ContextDrawer = ({ source }: Props) => {
  const contextBefore = source.context_before || 'None recorded';
  const contextAfter = source.context_after || 'None recorded';
  const sourceAnnotations = source.annotations || [];

  return (
    <details className="context-drawer">
      <summary>Adjacent context and edition notes</summary>
      <p className="mapping-note">
        Edition notes and uncertainty markers are source context, not the author's running text.
        TEI labels may not establish whether a note is a reference or textual apparatus; inspect the
        recorded wording and attributes. This digital witness is not a new collation.
      </p>
      <div id="context-grid">
        {[
          ['Context before', contextBefore],
          ['Context after', contextAfter],
          ['Page markers', source.page_markers || []],
        ].map(([heading, value]) => (
          <div key={heading} className="context-card">
            <h4>{heading}</h4>
            {typeof value === 'string' ? <p>{value}</p> : <pre>{stringify(value)}</pre>}
          </div>
        ))}
        <div className="context-card edition-context">
          <h4>Edition/source context</h4>
          {sourceAnnotations.length === 0 ? <p>None recorded</p> : (
            <div className="edition-annotation-list">
              {sourceAnnotations.map((annotation, index) => {
                const type = String(annotation.type || 'source_annotation');
                const label = type === 'source_note'
                  ? 'Source note'
                  : type === 'source_uncertainty'
                    ? 'Source uncertainty'
                    : type.replaceAll('_', ' ');
                const content = typeof annotation.content === 'string'
                  ? annotation.content
                  : stringify(annotation.content ?? '');

                return (
                  <article className="edition-annotation" key={String(annotation.annotation_id || index)}>
                    <h5>{label}</h5>
                    <dl>
                      <dt>Content</dt>
                      <dd>{content || <em>Empty marker; no text recorded</em>}</dd>
                      <dt>TEI marker</dt>
                      <dd>{String(annotation.marker || 'Not recorded')}</dd>
                      <dt>TEI attributes</dt>
                      <dd>{stringify(annotation.attributes || {})}</dd>
                      <dt>Source unit</dt>
                      <dd>{String(annotation.source_unit_id || 'Not linked')}</dd>
                      {annotation.annotation_id ? <>
                        <dt>Annotation ID</dt>
                        <dd>{String(annotation.annotation_id)}</dd>
                      </> : null}
                    </dl>
                  </article>
                );
              })}
            </div>
          )}
        </div>
      </div>
    </details>
  );
};
