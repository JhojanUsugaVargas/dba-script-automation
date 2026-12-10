-- Script de ejemplo seguro por lotes (50 registros por iteración)
SET NOCOUNT ON;

DECLARE @BatchSize INT = 50;
DECLARE @RowsAffected INT = 1;
DECLARE @TotalUpdated INT = 0;
DECLARE @Hoy DATE = CAST(GETDATE() AS DATE);

BEGIN TRY
    WHILE @RowsAffected > 0
    BEGIN
        BEGIN TRANSACTION;

        UPDATE TOP (@BatchSize) dbo.CtaInversion
        SET FechaVencimiento = NULL,
            Estado = 'LIMPIADA',
            UpdatedAt = SYSDATETIME()
        WHERE FechaVencimiento IS NOT NULL
          AND FechaVencimiento < @Hoy;

        SET @RowsAffected = @@ROWCOUNT;
        COMMIT TRANSACTION;

        IF @RowsAffected > 0
        BEGIN
            SET @TotalUpdated = @TotalUpdated + @RowsAffected;
            RAISERROR('Registros actualizados: %d', 0, 1, @TotalUpdated) WITH NOWAIT;
        END
    END

    RAISERROR('Total final actualizado: %d', 0, 1, @TotalUpdated) WITH NOWAIT;
END TRY
BEGIN CATCH
    IF @@TRANCOUNT > 0
        ROLLBACK TRANSACTION;
    THROW;
END CATCH;
GO
