# The final loss of each run of the demo experiment: a pipeline is a function of the data it declared with `use`.
# Its value is what it returns; nixsci writes it to values.json.
suppressMessages(library(dplyr))

function(data) {
  final <- data$demo$loss |>
    group_by(run) |>
    slice_max(epoch, n = 1) |>
    ungroup() |>
    select(run, seed, epsilon, final_loss = value)
  list(runs = nrow(final), final = final)
}
