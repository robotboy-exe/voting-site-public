// app/static/ballot-screens-model.js
// Pure model for the ballot editor's screens (no DOM). Self-hosted, no inline script.
//
// A ballot is an ordered list of cards. Each card has a boolean `join`: "show on the same
// screen as the position above". The first card never joins. A screen is a run of adjacent
// cards that starts at a card with join = false. Because a screen is *defined* as a run, every
// operation below keeps screens contiguous: nothing here can put a position between two members
// of one screen. The server rebuilds the same runs from the posted switches and stays the judge.
(function (root) {
  "use strict";

  // cards: array of {join: bool}. Returns array of arrays of indexes.
  function runsOf(cards) {
    var runs = [];
    cards.forEach(function (card, index) {
      if (index === 0 || !card.join) { runs.push([index]); }
      else { runs[runs.length - 1].push(index); }
    });
    return runs;
  }

  // Take runs of card objects and return the flat list with join flags rewritten.
  function flatten(runs) {
    var flat = [];
    runs.forEach(function (run) {
      run.forEach(function (card, at) { card.join = at > 0; flat.push(card); });
    });
    return flat;
  }

  function toRuns(cards) {
    return runsOf(cards).map(function (run) { return run.map(function (i) { return cards[i]; }); });
  }

  function locate(runs, card) {
    for (var r = 0; r < runs.length; r++) {
      var at = runs[r].indexOf(card);
      if (at !== -1) { return { run: r, at: at }; }
    }
    return null;
  }

  function swap(list, a, b) { var t = list[a]; list[a] = list[b]; list[b] = t; }

  // Move the whole screen holding `card` one screen up (-1) or down (+1).
  function moveScreen(cards, card, step) {
    var runs = toRuns(cards), where = locate(runs, card);
    if (!where) { return cards; }
    var to = where.run + step;
    if (to < 0 || to >= runs.length) { return cards; }
    swap(runs, where.run, to);
    return flatten(runs);
  }

  // Move one card to the end of the previous screen (-1) or the start of the next screen (+1).
  // If its screen had only that card, the screen disappears (it merged into the neighbour).
  function moveToScreen(cards, card, step) {
    var runs = toRuns(cards), where = locate(runs, card);
    if (!where) { return cards; }
    var to = where.run + step;
    if (to < 0 || to >= runs.length) { return cards; }
    runs[where.run].splice(where.at, 1);
    if (step < 0) { runs[to].push(card); } else { runs[to].unshift(card); }
    return flatten(runs.filter(function (run) { return run.length > 0; }));
  }

  // Move a card one place inside its own screen. Never crosses a screen boundary.
  function moveWithin(cards, card, step) {
    var runs = toRuns(cards), where = locate(runs, card);
    if (!where) { return cards; }
    var to = where.at + step, run = runs[where.run];
    if (to < 0 || to >= run.length) { return cards; }
    swap(run, where.at, to);
    return flatten(runs);
  }

  // One step up (-1) or down (+1) for a card: what the arrows in the Screens card do.
  //  - A card alone on its screen jumps over the whole neighbouring screen (never into it).
  //  - A card inside a joined screen moves within it, and leaves it only when moved past its edge,
  //    landing just outside as a screen of its own. Nothing here puts a card inside another screen.
  function step(cards, card, dir) {
    var runs = toRuns(cards), where = locate(runs, card);
    if (!where) { return cards; }
    var run = runs[where.run];
    if (run.length === 1) { return moveScreen(cards, card, dir); }
    var to = where.at + dir;
    if (to >= 0 && to < run.length) {
      swap(run, where.at, to);
      return flatten(runs);
    }
    run.splice(where.at, 1);
    runs.splice(dir < 0 ? where.run : where.run + 1, 0, [card]);
    return flatten(runs);
  }

  // Flip the link between a card and the card above it (join or split). The first card never joins.
  function toggleJoin(cards, card) {
    return setJoin(cards, card, !card.join);
  }

  // Remove a card. If it headed a screen, the next member becomes the head (never joins upward).
  function removeCard(cards, card) {
    var runs = toRuns(cards), where = locate(runs, card);
    if (!where) { return cards; }
    runs[where.run].splice(where.at, 1);
    return flatten(runs.filter(function (run) { return run.length > 0; }));
  }

  // Put a new card at the end as a screen of its own.
  function appendCard(cards, card) {
    var runs = toRuns(cards);
    runs.push([card]);
    return flatten(runs);
  }

  // Apply the switch of one card. Positions never move; only the screen boundary changes.
  function setJoin(cards, card, join) {
    var index = cards.indexOf(card);
    if (index < 0) { return cards; }
    card.join = index === 0 ? false : !!join;
    return cards;
  }

  // Screen number (1-based) of every card, in card order.
  function screenNumbers(cards) {
    var numbers = [], n = 0;
    cards.forEach(function (card, index) {
      if (index === 0 || !card.join) { n += 1; }
      numbers.push(n);
    });
    return numbers;
  }

  // Which moves are possible for a card: used to disable buttons.
  function options(cards, card) {
    var runs = toRuns(cards), where = locate(runs, card);
    if (!where) { return {}; }
    var size = runs[where.run].length;
    return {
      screenUp: where.run > 0, screenDown: where.run < runs.length - 1,
      toPrevious: where.run > 0, toNext: where.run < runs.length - 1,
      within: size > 1, withinUp: where.at > 0, withinDown: where.at < size - 1,
      stepUp: size > 1 || where.run > 0, stepDown: size > 1 || where.run < runs.length - 1,
      screenSize: size
    };
  }

  var api = {
    runsOf: runsOf, screenNumbers: screenNumbers, options: options, setJoin: setJoin,
    moveScreen: moveScreen, moveToScreen: moveToScreen, moveWithin: moveWithin,
    step: step, toggleJoin: toggleJoin,
    removeCard: removeCard, appendCard: appendCard
  };
  if (typeof module !== "undefined" && module.exports) { module.exports = api; }
  else { root.BallotScreens = api; }
})(typeof window !== "undefined" ? window : this);
