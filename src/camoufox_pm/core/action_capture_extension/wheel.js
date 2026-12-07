/* One ordinary scroll region, shared by source observation and follower playback. */
function wheelTarget(hit, deltaX, deltaY, {allowMissingAxis = false} = {}) {
  const root = document.scrollingElement;
  const nearest = (horizontal) => {
    const extent = horizontal ? 'scrollWidth' : 'scrollHeight';
    const viewport = horizontal ? 'clientWidth' : 'clientHeight';
    for (let node = hit; node instanceof HTMLElement; node = node.parentElement) {
      if (node[extent] <= node[viewport]) continue;
      const style = getComputedStyle(node);
      const overflow = horizontal ? style.overflowX : style.overflowY;
      if (node === root ? !['hidden', 'clip'].includes(overflow)
                        : ['auto', 'scroll'].includes(overflow)) return node;
    }
    return null;
  };
  const horizontal = deltaX !== 0 ? nearest(true) : null;
  const vertical = deltaY !== 0 ? nearest(false) : null;
  if (horizontal && vertical && horizontal !== vertical) return null;
  if (!allowMissingAxis && ((deltaX !== 0 && !horizontal) || (deltaY !== 0 && !vertical))) return null;
  const target = horizontal || vertical;
  if (!target) return null;
  const style = getComputedStyle(target);
  return style.direction === 'ltr' && style.writingMode === 'horizontal-tb' &&
    style.scrollSnapType === 'none' ? target : null;
}

function wheelSize(target) {
  return [target.clientWidth, target.clientHeight, target.scrollWidth, target.scrollHeight];
}

function wheelPosition(target) {
  return [target.scrollLeft, target.scrollTop];
}


function wheelRect(target) {
  if (target === document.scrollingElement) return [0, 0, innerWidth, innerHeight];
  const {left, top, width, height} = target.getBoundingClientRect();
  return [left, top, width, height].map(Math.round);
}

function wheelHitCanBeReviewed(hit) {
  // A page-world hit test can retarget a closed shadow tree to its host.
  return hit instanceof HTMLElement &&
    !/^(article|aside|blockquote|body|div|footer|h[1-6]|header|main|nav|p|section|span)$/.test(hit.localName);
}
